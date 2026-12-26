# -*- coding: utf-8 -*-
"""
netkeiba 产驹数据抓取 → 生成 data.js + 下载照片到 photos/
抓取内容：基本信息 + 马匹ID + 照片 + 5代血统
用于 GitHub Actions 定时自动更新；也可本地运行：python scrape_and_build.py
"""
import requests, re, time, json, sys, os, glob
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor, as_completed

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
SIRES = {
    'エピファネイア': '2010104155',
    'エフフォーリア': '2018105027',
}
SIRES_EN = {'エピファネイア': 'Epiphaneia', 'エフフォーリア': 'Efforia'}
WORKERS = 3
DELAY = 0.4
MIN_RECORDS = 1000  # 数据量异常时拒绝覆盖，防止把网站数据清空
MIN_THISWEEK = 3    # 本周出赛少于这个数就认为抓取失败，保留旧数据
PHOTO_DIR = 'photos'
NETKEIBA_COOKIE = (os.environ.get('NETKEIBA_COOKIE', '')
                   .replace('；', ';')      # 兼容中文输入法的全角分号「；」
                   .replace('　', ' ')      # 兼容全角空格
                   .strip())  # 登录cookie（本周出马完整列表需要会员）


def decode_page(r):
    """按响应头声明的 charset 解码页面，避免 netkeiba 更换编码后全站乱码。

    netkeiba 于 2026-11 从 EUC-JP 全面切换到 UTF-8（Content-Type 已声明 UTF-8）。
    优先用服务器声明的 charset；没声明时依次尝试 UTF-8 / EUC-JP 兜底。
    注意不要再用 r.encoding = 'euc-jp' 这种写死的方式。
    """
    m = re.search(r'charset=([\w-]+)', r.headers.get('Content-Type', ''), re.I)
    encs = ([m.group(1).lower()] if m else []) + ['utf-8', 'euc-jp']
    for enc in encs:
        try:
            return r.content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return r.content.decode('utf-8', 'replace')


def fetch(url, *, context=None):
    headers = dict(HEADERS)
    if NETKEIBA_COOKIE:
        headers['Cookie'] = NETKEIBA_COOKIE
    for _ in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=30)
            if context:
                print(f'{context} HTTP={r.status_code} bytes={len(r.content)} '
                      f'redirects={len(r.history)}', flush=True)
            if r.status_code == 200:
                return r
            if r.status_code in (401, 403, 429):
                return None
        except Exception as exc:
            if context:
                print(f'{context} request_error={type(exc).__name__}', flush=True)
            time.sleep(2)
    return None


def check_cookie_status():
    """检查 netkeiba cookie 是否仍有效：直接看本周出马页能读到几匹马。

    未登录/已过期时该页只显示 2 匹马并提示 premium；
    登录状态下能看到整页的完整名单。
    """
    import datetime
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    if not NETKEIBA_COOKIE:
        status = '未设置'
    else:
        try:
            url = f'https://db.netkeiba.com/sire/thisweek/{SIRES["エピファネイア"]}/?type=1'
            r = requests.get(url, headers={**HEADERS, 'Cookie': NETKEIBA_COOKIE}, timeout=25)
            txt = decode_page(r)
            n = txt.count('EntryHorseList_HorseName')
            if r.status_code != 200:
                status = f'无法判断（HTTP {r.status_code}）'
            elif n > 2:
                status = f'有效（出马页可见 {n} 匹）'
            elif 'EntryHorseList_premium' in txt:
                status = f'可能已过期（出马页只显示 {n} 匹，未登录状态每页只有 2 匹）'
            else:
                status = f'无法判断（{n} 匹）'
        except Exception as e:
            status = f'检查失败（{type(e).__name__}）'
    label = f'{now.isoformat()}  cookie={status}'
    print(f'cookie 状态: {status}', flush=True)
    try:
        with open('cookie_status.txt', 'w', encoding='utf-8') as f:
            f.write(label + '\n')
    except Exception:
        pass
    return status


def page_flags(soup):
    # 只输出结构信息，不记录 Cookie、响应正文或重定向 URL。
    return (f'password_form={bool(soup.select_one("input[type=password]"))} '
            f'premium={bool(soup.select_one(".EntryHorseList_premium"))}')


def explicit_empty(soup):
    # 只认可明确的无出赛提示；未知结构一律保留旧数据并报错。
    messages = {'今週の出走馬はいません', '今週の出走馬はありません', '出走予定馬はいません'}
    return (not soup.select_one('input[type=password], .EntryHorseList_premium')
            and any(t.strip().rstrip('。') in messages for t in soup.stripped_strings))


def scrape_list(sire_id, param='sire_id'):
    """列表页：拿到 马名/id/性别/生年/调教师/父/母/母父/马主/牧场

    param='sire_id' 按父名搜索；param='bms_id' 按母父搜索（netkeiba 有对称参数）。
    """
    horses = {}
    page = 1
    while True:
        url = f'https://db.netkeiba.com/horse/list.html?{param}={sire_id}&range=all&page={page}'
        context = f'list {param}={sire_id} page={page}'
        r = fetch(url, context=context)
        if not r:
            raise RuntimeError(f'{context} 请求失败，拒绝使用不完整列表')
        soup = BeautifulSoup(decode_page(r), 'html.parser')
        table = soup.find('table', class_='horse_list_table')
        if not table:
            raise RuntimeError(f'{context} 缺少 horse_list_table {page_flags(soup)}')
        before = len(horses)

        for tr in table.find_all('tr')[1:]:
            cells = tr.find_all('td')
            if len(cells) < 10:
                continue
            a = cells[1].find('a')
            if not a:
                continue
            name = a.get_text(strip=True)
            m = re.search(r'/horse/(\d+)/', a['href'])
            if not m or name in horses:
                continue

            def cell_text(i):
                return cells[i].get_text(strip=True) if i < len(cells) else ''

            def link_text(i):
                la = cells[i].find('a')
                return la.get_text(strip=True) if la else cell_text(i)

            horses[name] = {
                'horse_id': m.group(1),
                'sex': cell_text(2),
                'birth_year': cell_text(3),
                'trainer': cell_text(5).replace('[西]', '栗').replace('[東]', '美').replace('[地]', '地'),
                'sire': re.sub(r'\[\]$', '', link_text(6)).strip(),
                'dam': re.sub(r'\[\]$', '', link_text(7)).strip(),
                'bms': re.sub(r'\[\]$', '', link_text(8)).strip(),
                'owner': cell_text(9),
                'breeder': cell_text(10),
                'prize': cell_text(11),
            }

        added = len(horses) - before
        print(f'{context} table=1 added={added}', flush=True)
        if not added:
            raise RuntimeError(f'{context} 未解析出新记录，检查列结构和分页')
        max_pg = page
        for a in soup.find_all('a', href=True):
            m = re.search(r'page=(\d+)', a['href'])
            if m:
                max_pg = max(max_pg, int(m.group(1)))
        if page >= max_pg:
            break
        page += 1
        time.sleep(0.4)

    print(f'  列表页完成: {len(horses)} 匹', flush=True)
    return horses


def clean_ped_name(text):
    text = text.strip()
    text = re.sub(r'\[.*?\]', '', text)
    m = re.search(r'\d{4}|\d{1,2}-[a-z]|鹿毛|黒鹿毛|青鹿毛|青毛|栗毛|芦毛|白毛|栃栗毛', text)
    if m:
        text = text[:m.start()]
    text = re.sub(r'\s*\([米英仏愛加豪独伊露葡新]+\)\s*$', '', text)
    return text.strip()


def parse_pedigree(table):
    """把 netkeiba 血统表解析成嵌套树 {n:名字, i:id, s:父, d:母}"""
    cells = []
    for tr in table.find_all('tr'):
        for td in tr.find_all('td'):
            a = td.find('a')
            if not a:
                continue
            text = td.get_text(strip=True)
            m = re.search(r'/horse/([^/]+)/', a.get('href', ''))
            hid = m.group(1) if m else ''
            rs = td.get('rowspan', '') or '1'
            cells.append({'n': clean_ped_name(text), 'i': hid, 'rs': int(rs)})

    idx = [0]

    def build():
        node = cells[idx[0]]
        idx[0] += 1
        r = {'n': node['n'], 'i': node['i']}
        if node['rs'] > 1:
            r['s'] = build()
            r['d'] = build()
        return r

    if not cells:
        return None
    sire = build()
    dam = build() if idx[0] < len(cells) else None
    return {'s': sire, 'd': dam}


def parse_year(v):
    if not v:
        return None
    m = re.search(r'\d{4}', str(v))
    return int(m.group(0)) if m else None


def parse_prize(v):
    if not v:
        return None
    try:
        return float(str(v).replace(',', '').strip())
    except ValueError:
        return None


def scrape_results(hid):
    """战绩页：抓取全部比赛履历（含人气，按表头定位列，避免索引错位）"""
    r = fetch(f'https://db.netkeiba.com/horse/result/{hid}/')
    if not r:
        return []
    soup = BeautifulSoup(decode_page(r), 'html.parser')
    table = soup.find('table', class_='db_h_race_results')
    if not table:
        return []
    headers = []
    thead = table.find('thead') or table.find('tr')
    if thead:
        headers = [th.get_text(strip=True) for th in thead.find_all(['th', 'td'])]

    def col(*names):
        for i, h in enumerate(headers):
            if any(n in h for n in names):
                return i
        return None

    i_date = col('日付')
    i_venue = col('開催')
    i_race = col('レース名')
    i_pos = col('着順')
    i_jockey = col('騎手')
    i_dist = col('距離')
    i_pop = col('人気')
    i_time = col('タイム')
    i_margin = col('着差')
    i_pass = col('通過')
    i_agari = col('上り')  # 注意：不是「上がり指数」，后者是指数且多为会员数据
    i_weight = col('馬体重')

    races = []
    for tr in table.find_all('tr')[1:]:
        cells = [c.get_text(strip=True) for c in tr.find_all('td')]
        if not cells:
            continue

        def get(i):
            v = cells[i] if i is not None and i < len(cells) else ''
            v = str(v or '').strip()
            # netkeiba 用 ** / - 表示无数据（如不计时的比赛），统一清空
            return '' if v in ('**', '-', '--', '—') else v

        races.append({
            'date': get(i_date), 'venue': get(i_venue), 'race': get(i_race),
            'pos': get(i_pos), 'jockey': get(i_jockey), 'dist': get(i_dist),
            'pop': get(i_pop), 'time': get(i_time), 'margin': get(i_margin),
            'pass': get(i_pass), 'agari': get(i_agari), 'weight': get(i_weight),
        })
    return races


def extract_color(soup):
    """从 horse_title 提取毛色"""
    colors = ['黒鹿毛', '青鹿毛', '青毛', '鹿毛', '栗毛', '芦毛', '白毛', '栃栗毛']
    title_div = soup.find('div', class_='horse_title')
    if title_div:
        txt01 = title_div.find('p', class_='txt_01')
        if txt01:
            txt = txt01.get_text(strip=True)
            for c in colors:
                if c in txt:
                    return c
    for table in soup.find_all('table'):
        for tr in table.find_all('tr'):
            th = tr.find('th')
            td = tr.find('td')
            if th and td and th.get_text(strip=True) == '毛色':
                txt = td.get_text(strip=True)
                for c in colors:
                    if c in txt:
                        return c
    return None


def detect_status(soup):
    """判断马匹状态：現役 / 退役・繁殖 / 退役"""
    txt = soup.get_text()
    if '現役' in txt:
        return '現役'
    for a in soup.find_all('a', href=True):
        if a.get_text(strip=True) in ('種牡馬', '繁殖牝馬'):
            return '退役・繁殖'
    if '抹消' in txt or '引退' in txt:
        return '退役'
    return None


def check_jbis_breeding(name, sex):
    """查 JBIS 确认马匹是否已入繁殖（種牡馬/繁殖牝馬），是返回 '退役・繁殖'，否则 None。

    netkeiba 对「退役但产驹还没出生」的繁殖马会误标为退役（页面没有種牡馬/繁殖牝馬标签），
    用 JBIS 交叉核对纠正。失败（超时/403/解析异常/找不到）一律返回 None，不影响原状态。
    """
    if sex not in ('牡', '牝'):
        return None
    try:
        # 1) 用马名搜索 JBIS，取第一个结果（同名马按年份区分的情况很少，先取第一个）
        r = requests.get('https://www.jbis.or.jp/horse/result/',
                         params={'keyword': name}, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(decode_page(r), 'html.parser')
        jbis_id = None
        for a in soup.find_all('a', href=True):
            m = re.search(r'/horse/(\d+)/', a['href'])
            if m:
                jbis_id = m.group(1)
                break
        if not jbis_id:
            return None
        # 2) 访问详情页，判断繁殖标识
        r2 = requests.get(f'https://www.jbis.or.jp/horse/{jbis_id}/', headers=HEADERS, timeout=15)
        if r2.status_code != 200:
            return None
        txt = decode_page(r2)
        if sex == '牝' and ('繁殖牝馬情報' in txt or '繁殖牝馬' in txt):
            return '退役・繁殖'
        if sex == '牡' and ('種牡馬情報' in txt or '種牡馬' in txt):
            return '退役・繁殖'
    except Exception:
        pass
    return None


def scrape_detail(session, hid):
    """详情页：拿到 英字名/生日/毛色/拍卖价/募集价/成绩/照片URL"""
    r = session.get(f'https://db.netkeiba.com/horse/{hid}/', timeout=30)
    if r.status_code != 200:
        return {}
    soup = BeautifulSoup(decode_page(r), 'html.parser')
    d = {}

    title = soup.find('title')
    if title:
        m = re.search(r'\(([^)]+)\)', title.text.strip())
        if m:
            en = m.group(1).strip()
            # 只接受含拉丁字母的英字名；未登录马/当岁马的括号里是母名+年份的片假名
            if re.search(r'[A-Za-z]', en):
                d['en'] = en

    d['color'] = extract_color(soup)

    for table in soup.find_all('table'):
        for tr in table.find_all('tr'):
            th = tr.find('th')
            td = tr.find('td')
            if not th or not td:
                continue
            k = th.get_text(strip=True)
            v = td.get_text(strip=True)
            if k == '生年月日':
                m = re.search(r'(\d+)年(\d+)月(\d+)日', v)
                if m:
                    d['bd'] = f'{m.group(2)}.{m.group(3)}'
            elif k == 'セリ取引価格':
                if v and v != '-':
                    d['auction'] = v
            elif k == '募集情報':
                d['raise'] = v
            elif k == '通算成績':
                rec = re.sub(r'\s*\[.*\]', '', v)
                rec = rec.replace('戦', '战').replace('勝', '胜')
                d['rec'] = rec
            elif k == '調教師':
                # 「木村哲也(美浦)」→「美木村哲也」；地方则用「地」前缀
                mm = re.match(r'^(.+?)[（(](.+?)[）)]$', v)
                if mm:
                    area = mm.group(2)
                    prefix = '栗' if area.startswith('栗東') else ('美' if area.startswith('美浦') else '地')
                    d['trainer'] = prefix + mm.group(1)
                elif v:
                    d['trainer'] = '地' + v
            elif k == '馬主':
                d['owner'] = v
            elif k == '生産者':
                d['farm'] = v
            elif k.startswith('獲得賞金'):
                num = parse_prize(re.sub(r'[^0-9.,]', '', v))
                if '中央' in k:
                    d['prize_c'] = num
                elif '地方' in k:
                    d['prize_l'] = num

    for img in soup.find_all('img'):
        src = img.get('src', '')
        if 'show_photo.php' in src:
            d['photo_url'] = src
            break

    d['status'] = detect_status(soup)
    return d


def download_photo(session, hid, url):
    """下载照片到 photos/，已存在则跳过"""
    existing = glob.glob(os.path.join(PHOTO_DIR, f'{hid}.*'))
    if existing:
        return os.path.relpath(existing[0], '.').replace('\\', '/')
    try:
        r = session.get(url, timeout=30)
        ct = r.headers.get('content-type', '')
        if r.status_code == 200 and 'image' in ct:
            ext = '.png' if 'png' in ct else ('.gif' if 'gif' in ct else '.jpg')
            path = os.path.join(PHOTO_DIR, f'{hid}{ext}')
            with open(path, 'wb') as f:
                f.write(r.content)
            return f'{PHOTO_DIR}/{hid}{ext}'
    except Exception:
        pass
    return None


def scrape_ped(hid):
    """血统页：解析 5 代血统树"""
    r = fetch(f'https://db.netkeiba.com/horse/ped/{hid}/')
    if not r:
        return None
    soup = BeautifulSoup(decode_page(r), 'html.parser')
    tables = soup.find_all('table')
    if not tables:
        return None
    return parse_pedigree(tables[0])


DETAIL_DIR = 'detail'


def write_detail_files(records):
    """把血统/战绩拆成每匹马一个小文件 detail/{id}.js，详情页按需加载"""
    os.makedirs(DETAIL_DIR, exist_ok=True)
    for h in records:
        hid = h.get('id')
        if not hid:
            continue
        payload = {'ped': h.get('ped'), 'races': h.get('races') or []}
        with open(os.path.join(DETAIL_DIR, f'{hid}.js'), 'w', encoding='utf-8') as f:
            f.write('window.__DETAIL = window.__DETAIL || {};\n')
            f.write('window.__DETAIL[' + json.dumps(hid) + '] = ' +
                    json.dumps(payload, ensure_ascii=False) + ';\n')


def load_old_ped():
    """从 detail/{id}.js 读取已抓的血统（血统不变，可复用省请求）"""
    ped_map = {}
    try:
        for path in glob.glob(os.path.join(DETAIL_DIR, '*.js')):
            with open(path, encoding='utf-8') as f:
                content = f.read()
            m = re.search(r'window\.__DETAIL\[[^\]]*\]\s*=\s*(\{.*\})\s*;', content, re.S)
            if not m:
                continue
            try:
                payload = json.loads(m.group(1))
            except Exception:
                continue
            hid = os.path.splitext(os.path.basename(path))[0]
            if payload.get('ped'):
                ped_map[hid] = payload['ped']
    except Exception:
        pass
    return ped_map


def scrape_horse(hid, ped_map, name=None, sex=None):
    """一匹马：详情 + 照片下载 + 血统（可复用）+ 战绩 + 繁殖状态 JBIS 核对"""
    session = requests.Session()
    session.headers.update(HEADERS)
    detail = scrape_detail(session, hid)
    url = detail.pop('photo_url', None)
    detail['photo'] = download_photo(session, hid, url) if url else None
    detail['ped'] = ped_map.get(str(hid)) or scrape_ped(hid)
    detail['races'] = scrape_results(hid)
    # 退役马交叉核对 JBIS，纠正「退役但实际已入繁殖」的误标
    if detail.get('status') == '退役' and name and sex in ('牡', '牝'):
        breed = check_jbis_breeding(name, sex)
        if breed:
            detail['status'] = breed
    return detail


def scrape_bms(ped_map):
    """母父数据集：エピファネイア 作为母父（外祖父）的产驹。

    netkeiba 的列表页支持对称的 bms_id 参数：
    horse/list.html?bms_id=<种马ID>&range=all&page=N
    列结构和 sire_id 完全一致，所以直接复用 scrape_list。
    """
    horses = scrape_list(SIRES['エピファネイア'], param='bms_id')
    print(f'母父数据：找到 {len(horses)} 匹', flush=True)
    if not horses:
        return []

    items = list(horses.items())
    detail_map = {}
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(scrape_horse, h['horse_id'], ped_map, name, h['sex']): name for name, h in items}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                detail_map[name] = fut.result()
            except Exception:
                detail_map[name] = {}
            done += 1
            if done % 50 == 0:
                print(f'    {done}/{len(items)}', flush=True)
            time.sleep(DELAY / WORKERS)

    out = []
    for name, h in items:
        det = detail_map.get(name, {})
        out.append({
            'name': name,
            'id': h['horse_id'],
            'en': det.get('en'),
            'dam': h['dam'] or None,
            'bd': det.get('bd') or h['birth_year'] or None,
            'sex': h['sex'] or None,
            'color': det.get('color'),
            'bms': 'エピファネイア',
            'farm': h['breeder'] or None,
            'owner': h['owner'] or None,
            'trainer': h['trainer'] or None,
            'raise': det.get('raise'),
            'auction': det.get('auction'),
            'rec': det.get('rec'),
            'status': det.get('status'),
            'photo': det.get('photo'),
            'ped': det.get('ped'),
            'year': parse_year(h['birth_year']),
            'prize': parse_prize(h['prize']),
            'races': det.get('races', []),
            'sire': h['sire'] or None,
            'sireEn': None,
        })
    return out


DIST_BANDS = [('短', 0, 1400), ('英', 1401, 1800), ('中', 1801, 2400), ('长', 2401, 99999)]


def _surface_of(dist):
    d = str(dist or '')
    if '障' in d:
        return '障'
    if 'ダ' in d:
        return 'ダ'
    if '芝' in d:
        return '芝'
    return '他'


def _band_of(dist):
    m = re.search(r'(\d{3,4})', str(dist or ''))
    if not m:
        return '?'
    n = int(m.group(1))
    for name, lo, hi in DIST_BANDS:
        if lo <= n <= hi:
            return name
    return '?'


def compute_stats(records):
    """按种马统计场地/距离的出走与胜利（只统计有明确着順的比赛）"""
    out = {}
    for h in records:
        sire = h.get('sire')
        if not sire:
            continue
        s = out.setdefault(sire, {'total': {'runs': 0, 'wins': 0},
                                  'surface': {}, 'distance': {}})
        for r in (h.get('races') or []):
            pos = str(r.get('pos') or '').strip()
            if not pos.isdigit():
                continue
            win = pos == '1'
            s['total']['runs'] += 1
            s['total']['wins'] += 1 if win else 0
            for key, name in (('surface', _surface_of(r.get('dist'))),
                              ('distance', _band_of(r.get('dist')))):
                d = s[key].setdefault(name, {'runs': 0, 'wins': 0})
                d['runs'] += 1
                d['wins'] += 1 if win else 0
    return out


def write_stats(records):
    """生成 stats.js（店长页的产驹适性统计）"""
    stats = compute_stats(records)
    with open('stats.js', 'w', encoding='utf-8') as f:
        f.write('// 本文件由 scrape_and_build.py 自动生成\nconst 产驹统计 = ' +
                json.dumps(stats, ensure_ascii=False) + ';\n')
    print('已写入 stats.js', flush=True)


def bump_asset_version():
    """更新 index.html 里的资源版本号，避免浏览器缓存旧数据"""
    import datetime
    v = datetime.datetime.now().strftime('%Y%m%d%H')
    try:
        if not os.path.exists('index.html'):
            return
        with open('index.html', encoding='utf-8') as f:
            c = f.read()
        c2 = re.sub(r'\?v=[0-9A-Za-z]+', f'?v={v}', c)
        if c2 != c:
            with open('index.html', 'w', encoding='utf-8') as f:
                f.write(c2)
            print(f'资源版本号 → {v}', flush=True)
    except Exception:
        pass


def add_update_entry(text):
    """往 updates.js 的「数据更新」列表加一条记录（同一天可多条，同类不重复）"""
    import datetime
    today = datetime.date.today().isoformat()
    entry = {'date': today, 'text': text}
    func = []
    data = []
    if os.path.exists('updates.js'):
        with open('updates.js', encoding='utf-8') as f:
            content = f.read()
        m = re.search(r'const 功能更新 = (\[.*?\]);', content, re.S)
        if m:
            try:
                func = json.loads(m.group(1))
            except Exception:
                func = []
        m2 = re.search(r'const 数据更新 = (\[.*?\]);', content, re.S)
        if m2:
            try:
                data = json.loads(m2.group(1))
            except Exception:
                data = []
    if not any(x.get('date') == today and x.get('text') == text for x in data):
        data = [entry] + data
    js = '// 数据更新由脚本自动维护；功能更新请手动编辑\n'
    js += 'const 功能更新 = ' + json.dumps(func, ensure_ascii=False) + ';\n'
    js += 'const 数据更新 = ' + json.dumps(data, ensure_ascii=False) + ';\n'
    with open('updates.js', 'w', encoding='utf-8') as f:
        f.write(js)


def update_changelog(count):
    """更新产驹数据时记录一条（兼容旧调用）"""
    add_update_entry(f'更新产驹数据（{count}匹）')


_GRADE_MAP = {'Ⅰ': '1', 'Ⅱ': '2', 'Ⅲ': '3', 'I': '1', '1': '1', '2': '2', '3': '3'}


def _race_grade(text):
    """从 '(GⅠ)' / '(G1)' 这类标注里提取 G1/G2/G3"""
    m = re.search(r'\(G\s*([ⅠⅡⅢI123])\)', text or '')
    return 'G' + _GRADE_MAP[m.group(1)] if m else None


def classify_race(name):
    """根据赛事名判断赛事级别"""
    if not name:
        return ''
    grade = _race_grade(name)
    if grade:
        return grade
    if 'リステッド' in name or re.search(r'\(L\)', name):
        return '表列赛'
    if 'オープン' in name or '(OP)' in name:
        return '公开赛'
    if '新馬' in name:
        return '新马'
    if '未勝利' in name:
        return '未胜利'
    if '1勝' in name:
        return '一胜级'
    if '2勝' in name:
        return '二胜级'
    if '3勝' in name:
        return '三胜级'
    return ''  # 无法判断则留空


def classify_race_from_title(title):
    """从赛事页标题判断准确级别（G1/G2/G3/表列赛…）"""
    if not title:
        return ''
    grade = _race_grade(title)
    if grade:
        return grade
    if 'リステッド' in title or re.search(r'\(L\)', title):
        return '表列赛'
    if 'オープン' in title:
        return '公开赛'
    if '新馬' in title:
        return '新马'
    if '未勝利' in title:
        return '未胜利'
    if re.search(r'[1１]勝', title):
        return '一胜级'
    if re.search(r'[2２]勝', title):
        return '二胜级'
    if re.search(r'[3３]勝', title):
        return '三胜级'
    return ''


_race_cls_cache = {}


def _race_host(race_id):
    """赛事 ID 第 5-6 位是赛场代码：JRA 01-10，地方 30 以上"""
    return 'nar.netkeiba.com' if race_id[4:6] >= '30' else 'race.netkeiba.com'


def get_race_info(race_id):
    """从赛事页获取准确级别 + 开赛时间（北京时间，带缓存）

    返回 {'cls': 'G1', 'time': '15:40'}，取不到的字段为空字符串。
    日本时间与北京时间差 1 小时，这里直接换算成北京时间。
    """
    if not race_id:
        return {'cls': '', 'time': ''}
    if race_id in _race_cls_cache:
        return _race_cls_cache[race_id]
    info = {'cls': '', 'time': ''}
    for kind in ('shutuba', 'result'):
        try:
            r = requests.get(f'https://{_race_host(race_id)}/race/{kind}.html?race_id={race_id}',
                             headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            if not info['cls']:
                title = soup.title.get_text(strip=True) if soup.title else ''
                info['cls'] = classify_race_from_title(title)
            if not info['time']:
                m = re.search(r'(\d{1,2}):(\d{2})\s*発走', soup.get_text())
                if m:
                    h, mi = int(m.group(1)), int(m.group(2))
                    info['time'] = f'{(h - 1) % 24:02d}:{mi:02d}'  # JST → 北京时间
            if info['cls'] and info['time']:
                break
        except Exception:
            pass
        time.sleep(0.3)  # 放慢请求，避免被 netkeiba 限流
    _race_cls_cache[race_id] = info
    return info


def get_race_class(race_id):
    """兼容旧调用：只取赛事级别"""
    return get_race_info(race_id)['cls']


_race_entries_cache = {}


def get_race_entries(race_id):
    """从出马表页抓取 {马名: 马番}（闸位），失败返回空字典"""
    if not race_id:
        return {}
    if race_id in _race_entries_cache:
        return _race_entries_cache[race_id]
    out = {}
    try:
        r = requests.get(f'https://{_race_host(race_id)}/race/shutuba.html?race_id={race_id}',
                         headers=HEADERS, timeout=30)
        if r.status_code == 200:
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            for tr in soup.find_all('tr'):
                a = tr.find('a', href=re.compile(r'/horse/\d+/'))
                if not a:
                    continue
                name = a.get_text(strip=True)
                nums = []
                for td in tr.find_all('td')[:4]:
                    t = td.get_text(strip=True)
                    if re.fullmatch(r'\d{1,2}', t):
                        nums.append(t)
                if name and nums:
                    # 出马表前两列一般是 枠 和 馬番，取第二个；只有一个就取它
                    out[name] = nums[1] if len(nums) >= 2 else nums[0]
    except Exception:
        pass
    time.sleep(0.2)
    _race_entries_cache[race_id] = out
    return out


def date_from_race_id(race_id):
    """从地方赛事(nar)race_id 提取真实日期，失败返回 None。

    nar 的 race_id 是 12 位：YYYY(4) + 赛场代码(2) + 月(2) + 日(2) + 场次(2)
    例如 202635102011 → 2026 35(盛冈) 10月 20日 11R → 10月20日。
    netkeiba 的「本周出马」页面有时会把相邻几天的比赛归到同一个日期标题下
    导致错位，用 race_id 里的月日兜底更可靠。
    """
    if not race_id or len(race_id) < 10:
        return None
    try:
        mo, d = int(race_id[6:8]), int(race_id[8:10])
    except ValueError:
        return None
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f'{mo}月{d}日'


def _month_day(s):
    """把 '10月18日' 或 '2026/10/18' 转成 '1018'，用于比较日期"""
    s = s or ''
    m = re.search(r'(\d{1,2})月(\d{1,2})日', s)
    if m:
        return f'{int(m.group(1)):02d}{int(m.group(2)):02d}'
    m = re.search(r'/(\d{1,2})/(\d{1,2})', s)
    if m:
        return f'{int(m.group(1)):02d}{int(m.group(2)):02d}'
    return None


def filter_false_runners(runners):
    """过滤掉 netkeiba 页面误标的「报了名但没出赛」的记录。

    对每条中央・結果確定的记录，查该马真实战绩，若战绩里没有同月同日的比赛，
    说明这匹马当天其实没出赛（页面残留的出马表），丢弃该记录。
    """
    cache = {}
    out = []
    for r in runners:
        keep = True
        if r.get('region') == '中央' and r.get('status') == '結果確定' and r.get('id'):
            hid = r['id']
            if hid not in cache:
                try:
                    cache[hid] = [race.get('date') or '' for race in scrape_results(hid)]
                except Exception:
                    cache[hid] = None
                time.sleep(0.25)  # 放慢请求，避免被限流
            dates = cache[hid]
            if dates is not None:
                target = _month_day(r.get('date'))
                if target and not any(_month_day(d) == target for d in dates):
                    keep = False
        if keep:
            out.append(r)
    return out


def scrape_thisweek():
    """抓取本周出马（两个种马 × 中央/地方）"""
    runners = []
    for sire, sire_id in SIRES.items():
        for rtype, region in (('1', '中央'), ('2', '地方')):
            url = f'https://db.netkeiba.com/sire/thisweek/{sire_id}/?type={rtype}'
            context = f'thisweek sire={sire_id} type={rtype}'
            r = fetch(url, context=context)
            if not r:
                raise RuntimeError(f'{context} 请求失败，保留旧数据')
            before = len(runners)
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            for block in soup.find_all('section', class_='EntryHorseList_Block'):
                day_el = block.find('h3', class_='EntryHorseList_Day')
                day = day_el.get_text(strip=True) if day_el else ''
                for race_block in block.find_all('section', class_='EntryHorseList_RaceBlock'):
                    info = race_block.find('div', class_='EntryHorseList_RaceInfo')
                    race_num = race_name = race_status = ''
                    race_id = ''
                    if info:
                        rn = info.find('span', class_='EntryHorseList_RaceNum')
                        race_num = rn.get_text(strip=True) if rn else ''
                        rnm = info.find('span', class_='EntryHorseList_RaceName')
                        race_name = rnm.get_text(strip=True) if rnm else ''
                        rs = info.find('span', class_='EntryHorseList_RaceStatus')
                        race_status = rs.get_text(strip=True) if rs else ''
                        rlink = info.find('a', class_='EntryHorseList_RaceLink')
                        if rlink:
                            m = re.search(r'race_id=(\d+)', rlink.get('href', ''))
                            race_id = m.group(1) if m else ''
                    info = get_race_info(race_id) if race_id else {'cls': '', 'time': ''}
                    cls = info['cls'] or classify_race(race_name)
                    start_time = info['time']
                    # 中央赛事从出马表页补抓马番（闸位）
                    entries = get_race_entries(race_id) if (race_id and region == '中央') else {}
                    for li in race_block.find_all('li'):
                        na = li.find('a', class_='EntryHorseList_HorseName')
                        if not na:
                            continue
                        name = na.get_text(strip=True)
                        m = re.search(r'/horse/(\d+)/', na.get('href', ''))
                        hid = m.group(1) if m else ''
                        j_el = li.find('span', class_='EntryHorseList_Jockey')
                        jockey = j_el.get_text(strip=True) if j_el else ''
                        f_el = li.find('span', class_='EntryHorseList_Favorite')
                        fav = f_el.get_text(strip=True) if f_el else ''
                        o_el = li.find('span', class_='EntryHorseList_Order')
                        order = o_el.get_text(strip=True) if o_el else ''
                        n_el = li.find('div', class_='PcHorseNo')
                        num = n_el.get_text(strip=True) if n_el else ''
                        date = (date_from_race_id(race_id) if region == '地方' else None) or day
                        runners.append({
                            'date': date, 'time': start_time,
                            'rid': race_id,
                            'race': f'{race_num} {race_name}'.strip(),
                            'cls': cls,
                            'status': race_status, 'name': name, 'id': hid,
                            'jockey': jockey, 'fav': fav, 'order': order,
                            'num': num or entries.get(name, ''),
                            'sire': sire, 'region': region,
                        })
            added = len(runners) - before
            print(f'{context} parsed={added} {page_flags(soup)}', flush=True)
            if not added and not explicit_empty(soup):
                raise RuntimeError(f'{context} 未识别出赛列表，保留旧数据')
    if not runners:  # 所有页面都明确提示无出赛
        return []
    # 按日期 + 开赛时间排序（无时间的排在当天最后）
    def _date_key(r):
        m = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date', ''))
        return (int(m.group(1)), int(m.group(2))) if m else (99, 99)

    runners.sort(key=lambda r: (_date_key(r), r.get('time') or '99:99'))
    valid = filter_false_runners(runners)
    if len(valid) < MIN_THISWEEK:
        raise RuntimeError(f'出赛记录不足（{len(valid)} < {MIN_THISWEEK}），保留旧数据')
    return valid


def load_thisweek():
    """读取现有 thisweek.js"""
    try:
        with open('thisweek.js', encoding='utf-8') as f:
            c = f.read()
        m = re.search(r'=\s*(\[.*?\])\s*;', c, re.S)
        return json.loads(m.group(1)) if m else []
    except Exception:
        return []


def _tw_key(r):
    m = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date', ''))
    md = f'{int(m.group(1)):02d}{int(m.group(2)):02d}' if m else ''
    return (md, r.get('race', ''), r.get('name', ''))


def _week_bounds(offset=0):
    """返回 (周一, 周日)；offset=1 表示上一周"""
    import datetime
    today = datetime.date.today()
    mon = today - datetime.timedelta(days=today.weekday()) - datetime.timedelta(weeks=offset)
    return mon, mon + datetime.timedelta(days=6)


def _runner_date(r):
    import datetime
    m = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date', '') or '')
    if not m:
        return None
    try:
        return datetime.date(datetime.date.today().year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


def thisweek_count(runners):
    """只数本周（周一~周日）的条目，用于更新日志"""
    mon, sun = _week_bounds(0)
    return sum(1 for r in runners if _runner_date(r) and mon <= _runner_date(r) <= sun)


def merge_thisweek(new, old):
    """合并新旧出赛数据：保留旧数据里已经跑完的比赛，避免页面刷新后丢失结果。

    只保留本周和上一周的旧数据（上一周用于周一早上「上周出赛」的兜底），
    否则文件会无限累积，日志里的数量也会越报越多。
    """
    m = {_tw_key(r): r for r in new}
    keep_from, _ = _week_bounds(1)
    for r in old:
        # 丢弃历史乱码残留（netkeiba 2026-11 换编码期间产生的坏数据）
        if '�' in json.dumps(r, ensure_ascii=False):
            continue
        d = _runner_date(r)
        if d and d < keep_from:
            continue
        k = _tw_key(r)
        if k not in m:
            m[k] = r

    def dk(r):
        m2 = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date', ''))
        return (int(m2.group(1)), int(m2.group(2))) if m2 else (99, 99)

    out = list(m.values())
    out.sort(key=lambda r: (dk(r), r.get('time') or '99:99'))
    return out


_race_result_cache = {}


def race_results_map(race_id):
    """从赛事结果页解析 {horse_id: (着順, 人気)}（实时更新，比马匹战绩页可靠）"""
    if not race_id:
        return {}
    if race_id in _race_result_cache:
        return _race_result_cache[race_id]
    out = {}
    try:
        r = requests.get(f'https://race.netkeiba.com/race/result.html?race_id={race_id}',
                         headers=HEADERS, timeout=30)
        if r.status_code == 200:
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            table = None
            for t in soup.find_all('table'):
                if '着順' in t.get_text():
                    table = t
                    break
            if table:
                head_tr = table.find('tr')
                heads = []
                if head_tr:
                    heads = [c.get_text(strip=True) for c in head_tr.find_all(['th', 'td'])]

                def idx(*names):
                    for i, h in enumerate(heads):
                        if any(n in h for n in names):
                            return i
                    return None

                i_pos, i_pop = idx('着順'), idx('人気')
                if i_pos is None:
                    i_pos = 0  # 兜底：结果表第一列通常是着順
                for tr in table.find_all('tr'):
                    a = tr.find('a', href=re.compile(r'/horse/(\d+)'))
                    if not a:
                        continue
                    hid = re.search(r'/horse/(\d+)', a['href']).group(1)
                    cells = [c.get_text(strip=True) for c in tr.find_all('td')]

                    def g(i):
                        return cells[i] if i is not None and i < len(cells) else ''

                    out[hid] = (g(i_pos), g(i_pop))
    except Exception:
        pass
    _race_result_cache[race_id] = out
    return out


_today_race_list_cache = {}


def today_race_list():
    """当天赛事列表：[(race_id, 链接文字, 上下文文本)]"""
    import datetime
    if 'list' in _today_race_list_cache:
        return _today_race_list_cache['list']
    jst = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    ds = jst.strftime('%Y%m%d')
    out = []
    try:
        r = requests.get(f'https://race.netkeiba.com/top/race_list.html?kaisai_date={ds}',
                         headers=HEADERS, timeout=30)
        if r.status_code == 200:
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            for a in soup.find_all('a', href=True):
                m = re.search(r'race_id=(\d{12})', a['href'])
                if not m:
                    continue
                text = a.get_text(strip=True)
                parent = a.find_parent(['li', 'tr', 'div', 'dl'])
                ptext = parent.get_text(' ', strip=True)[:120] if parent else text
                out.append((m.group(1), text, ptext))
    except Exception:
        pass
    _today_race_list_cache['list'] = out
    return out


def match_race_id(race_str, lst):
    """按「场地+场次」或赛事名，从当天列表里找 race_id"""
    m = re.match(r'(.+?)(\d+)R\s*(.*)', race_str or '')
    venue = m.group(1) if m else ''
    rn = m.group(2) if m else ''
    name = (m.group(3) if m else '')[:6]
    for rid, text, ptext in lst:
        if venue and venue in ptext and (rn + 'R') in ptext:
            return rid
    for rid, text, ptext in lst:
        if name and name in ptext:
            return rid
    return ''


VENUE_CODES = {'東京': '05', '京都': '08', '新潟': '04', '中山': '06', '阪神': '09',
               '中京': '07', '札幌': '01', '函館': '02', '福島': '03', '小倉': '10'}
MEET_CANDIDATES = [(5, 1), (4, 8), (4, 9), (4, 3), (4, 4), (5, 2)]


def guess_race_ids(race_str, year):
    m = re.match(r'(.+?)(\d+)R', race_str or '')
    if not m:
        return []
    venue, rn = m.group(1), int(m.group(2))
    code = VENUE_CODES.get(venue)
    if not code:
        return []
    return [f'{year}{code}{k:02d}{n:02d}{rn:02d}' for k, n in MEET_CANDIDATES]


_race_list_cache = {}


def race_list_for_date(ds):
    """当天赛事列表：[(race_id, 场次, 'HH:MM' JST)]"""
    if ds in _race_list_cache:
        return _race_list_cache[ds]
    out = []
    try:
        r = requests.get(f'https://race.netkeiba.com/top/race_list_sub.html?kaisai_date={ds}',
                         headers=HEADERS, timeout=30)
        if r.status_code == 200:
            soup = BeautifulSoup(decode_page(r), 'html.parser')
            seen = set()
            for a in soup.find_all('a', href=True):
                m = re.search(r'race_id=(\d{12})', a['href'])
                if not m:
                    continue
                rid = m.group(1)
                if rid in seen:
                    continue
                seen.add(rid)
                t = a.get_text(' ', strip=True)
                mt = re.search(r'(\d{1,2})R', t)
                mm = re.search(r'(\d{1,2}):(\d{2})', t)
                if not mt or not mm:
                    continue
                out.append((rid, int(mt.group(1)), f'{int(mm.group(1)):02d}:{mm.group(2)}'))
    except Exception:
        pass
    _race_list_cache[ds] = out
    return out


def fill_results(runners):
    """对最近 3 天已开赛的中央赛事补着顺/人气：日期+场次+开赛时间定位 race_id，再查结果页"""
    import datetime
    BJ = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(BJ)
    recent = set()
    for d in range(0, 3):
        day = now - datetime.timedelta(days=d)
        recent.add((day.month, day.day))
    changed = 0
    dbg = []
    for r in runners:
        if r.get('region') != '中央' or r.get('status') not in ('出馬表', ''):
            continue
        m = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date') or '')
        if not m or (int(m.group(1)), int(m.group(2))) not in recent:
            continue
        t = r.get('time') or ''
        if not re.fullmatch(r'\d{2}:\d{2}', t):
            continue
        hh, mm = int(t[:2]), int(t[3:])
        # 只有“今天”的比赛才需要等开赛；往日的比赛一律已结束
        if (int(m.group(1)), int(m.group(2))) == (now.month, now.day) and \
           now.hour * 60 + now.minute < hh * 60 + mm + 10:
            continue
        hid = r.get('id')
        if not hid:
            continue

        mo, dy = int(m.group(1)), int(m.group(2))
        year = now.year
        if mo == 12 and now.month == 1:
            year -= 1
        elif mo == 1 and now.month == 12:
            year += 1
        ds = f'{year}{mo:02d}{dy:02d}'

        rid = r.get('rid') or ''
        if not rid:
            rn_m = re.search(r'(\d+)R', r.get('race') or '')
            rn = int(rn_m.group(1)) if rn_m else None
            target = f'{(hh + 1) % 24:02d}:{mm:02d}'  # 北京时间 → 日本时间
            lst = race_list_for_date(ds)
            for cand, cno, ct in lst:
                if rn == cno and ct == target:
                    rid = cand
                    break
            if not rid and rn:
                only = [cand for cand, cno, _ in lst if cno == rn]
                if len(only) == 1:
                    rid = only[0]
            if rid:
                r['rid'] = rid

        if rid:
            res = race_results_map(rid)
            hit = res.get(str(hid))
            dbg.append(f'{r.get("name")} {hid} date={ds} rid={rid} 结果={len(res)} 命中={bool(hit)}')
            if hit:
                pos, pop = hit
                if pos:
                    r['order'] = pos
                    r['status'] = '結果確定'
                if pop:
                    r['fav'] = pop
                changed += 1
                continue
        # 兜底：查马匹战绩页（当天可能未更新）
        try:
            races = scrape_results(hid)
        except Exception:
            continue
        for rec in races:
            m2 = re.search(r'/(\d{1,2})/(\d{1,2})', rec.get('date') or '')
            if m2 and (int(m2.group(1)), int(m2.group(2))) == (mo, dy):
                if rec.get('pos'):
                    r['order'] = rec['pos']
                    r['status'] = '結果確定'
                if rec.get('pop'):
                    r['fav'] = rec['pop']
                changed += 1
                break
        time.sleep(0.2)
    if changed:
        print(f'已补全 {changed} 条赛果', flush=True)
    return runners


def dedupe_thisweek(rows):
    """同一匹马、同一天、同一场次只保留一条（优先保留已有着顺的）"""
    out = {}
    for r in rows:
        m = re.search(r'(\d{1,2})月(\d{1,2})日', r.get('date', ''))
        md = f'{int(m.group(1)):02d}{int(m.group(2)):02d}' if m else ''
        rn = re.search(r'(\d+)R', r.get('race', ''))
        key = (md, r.get('id') or r.get('name'), rn.group(1) if rn else '')
        prev = out.get(key)
        if not prev or (not prev.get('order') and r.get('order')):
            out[key] = r
    return list(out.values())


def write_thisweek(runners):
    js = '// 本文件由 scrape_and_build.py 自动生成\nconst 本周出马 = ' + \
        json.dumps(runners, ensure_ascii=False) + ';\n'
    with open('thisweek.js', 'w', encoding='utf-8') as f:
        f.write(js)
    print(f'已写入 thisweek.js（{len(runners)} 匹出赛）', flush=True)


WEEK_IMG_DIR = 'weekly'
_SERIF_PATHS = [
    r'C:\Windows\Fonts\simsun.ttc',
    '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc',
    '/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc',
]
_SANS_PATHS = [
    r'C:\Windows\Fonts\msyh.ttc',
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
]


def _load_font(paths, size):
    from PIL import ImageFont
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size, index=0)
            except Exception:
                continue
    return ImageFont.load_default()


def make_week_image(runners, ref_date=None, save_latest=True):
    """生成出赛表图片：weekly/latest.png + weekly/{周一}.png + weekly/{当天}.png

    ref_date 可指定参考日期（用于事后补生成某一周的图片）。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception:
        print('未安装 Pillow，跳过出赛表图片生成', flush=True)
        return
    import datetime

    BJ = datetime.timezone(datetime.timedelta(hours=8))
    now_real = datetime.datetime.now(BJ)
    now = ref_date or now_real
    mon = (now - datetime.timedelta(days=now.weekday())).date()
    sun = mon + datetime.timedelta(days=6)

    def md(s):
        m = re.search(r'(\d{1,2})月(\d{1,2})日', s or '')
        return (int(m.group(1)), int(m.group(2))) if m else None

    def in_week(r):
        v = md(r.get('date'))
        if not v:
            return False
        for y in (mon.year, sun.year):
            try:
                d = datetime.date(y, v[0], v[1])
            except ValueError:
                continue
            if mon <= d <= sun:
                return True
        return False

    WD = ['月', '火', '水', '木', '金', '土', '日']

    def date_label(s):
        v = md(s)
        if not v:
            return str(s or '')
        if re.search(r'[（(][月火水木金土日][）)]', s or ''):
            return s
        y = sun.year if (v[0] == 1 and mon.month == 12) else mon.year
        try:
            d = datetime.date(y, v[0], v[1])
        except ValueError:
            return str(s or '')
        return f'{v[0]}月{v[1]}日({WD[d.weekday()]})'

    # 只保留中央（JRA）赛事：地方赛事没有级别，且场地分散，图片上不放
    rows = sorted([r for r in runners
                   if in_week(r) and (r.get('region') or '中央') == '中央'],
                  key=lambda r: (md(r.get('date')) or (99, 99), r.get('time') or '99:99'))

    W = 1300
    pad = 56
    row_h = 46
    header_h = 250
    footer_h = 90
    H = header_h + max(1, len(rows)) * row_h + footer_h

    PAPER = (248, 245, 238); GREEN = (31, 59, 44); GOLD = (168, 135, 63)
    MUTED = (126, 122, 111); LINE = (226, 221, 207); INK = (34, 36, 31)
    RANK_BG = {1: (229, 194, 100), 2: (206, 211, 213), 3: (216, 164, 113)}
    GRAY_BG = (139, 139, 132)

    img = Image.new('RGB', (W, H), PAPER)
    d = ImageDraw.Draw(img)
    d.rectangle([24, 24, W - 24, H - 24], outline=(207, 199, 179), width=3)

    f_kick = _load_font(_SANS_PATHS, 18)
    f_title = _load_font(_SERIF_PATHS, 46)
    f_sub = _load_font(_SANS_PATHS, 22)
    f_head = _load_font(_SANS_PATHS, 20)
    f_cell = _load_font(_SANS_PATHS, 20)
    f_small = _load_font(_SANS_PATHS, 18)

    def tw(t, f):
        b = d.textbbox((0, 0), t, font=f)
        return b[2] - b[0]

    kicker = 'EPIPHANEIA PROGENY DATABASE'
    d.text(((W - tw(kicker, f_kick)) / 2, 66), kicker, font=f_kick, fill=MUTED)
    t1, t2 = '虾', '铺开张中'
    w1, w2 = tw(t1, f_title), tw(t2, f_title)
    x0 = (W - (w1 + 6 + w2)) / 2
    d.text((x0, 100), t1, font=f_title, fill=GOLD)
    d.text((x0 + w1 + 6, 100), t2, font=f_title, fill=GREEN)
    sub = f'本周出赛 · {mon.month}月{mon.day}日 – {sun.month}月{sun.day}日'
    d.text(((W - tw(sub, f_sub)) / 2, 170), sub, font=f_sub, fill=MUTED)
    d.rectangle([W // 2 - 30, 210, W // 2 + 30, 213], fill=GOLD)

    cols = [('日期', pad), ('时间', 212), ('闸位', 278), ('级别', 342),
            ('赛事', 412), ('马名', 722), ('骑手', 918), ('人气', 1038), ('着順', 1110)]
    y = header_h - 34
    d.line([pad, y + 30, W - pad, y + 30], fill=(207, 199, 179), width=2)
    for label, x in cols:
        d.text((x, y), label, font=f_head, fill=MUTED)

    def clip(t, maxw, f):
        t = str(t or '')
        if tw(t, f) <= maxw:
            return t
        while t and tw(t + '…', f) > maxw:
            t = t[:-1]
        return t + '…'

    y = header_h
    last_date = None
    for r in rows:
        date = date_label(r.get('date'))
        if date != last_date:
            d.line([pad, y - 4, W - pad, y - 4], fill=LINE, width=1)
            d.text((pad, y + 10), date, font=f_cell, fill=GREEN)
            last_date = date
        d.text((212, y + 10), clip(r.get('time'), 56, f_cell), font=f_cell, fill=INK)
        d.text((278, y + 10), clip(r.get('num'), 46, f_cell), font=f_cell, fill=MUTED)
        cls = r.get('cls') or ''
        d.text((342, y + 10), clip(cls, 62, f_small), font=f_small,
               fill=GOLD if cls.startswith('G') else MUTED)
        d.text((412, y + 10), clip(r.get('race'), 300, f_cell), font=f_cell, fill=INK)
        sire = r.get('sire') or ''
        dot_col = GOLD if sire == 'エピファネイア' else ((61, 111, 134) if 'エフフォーリア' in sire else MUTED)
        d.ellipse([704, y + 14, 714, y + 24], fill=dot_col)
        d.text((722, y + 10), clip(r.get('name'), 188, f_cell), font=f_cell, fill=GREEN)
        d.text((918, y + 10), clip(r.get('jockey'), 112, f_cell), font=f_cell, fill=INK)
        fav_disp = str(r.get('fav') or '').replace('番人気', '')
        d.text((1038, y + 10), clip(fav_disp, 66, f_cell), font=f_cell, fill=MUTED)
        order = str(r.get('order') or '').strip()
        if order:
            bg = RANK_BG.get(int(order)) if order.isdigit() and 1 <= int(order) <= 3 else GRAY_BG
            fg = INK if order in ('1', '2', '3') else (255, 255, 255)
            bw = max(34, tw(order, f_small) + 18)
            bx = 1110
            d.rounded_rectangle([bx, y + 8, bx + bw, y + 36], radius=3, fill=bg)
            d.text((bx + (bw - tw(order, f_small)) / 2, y + 10), order, font=f_small, fill=fg)
        y += row_h

    if not rows:
        d.text((pad, header_h + 20), '本周暂无产驹出赛', font=f_cell, fill=MUTED)

    foot_y = H - 66
    d.line([pad, foot_y - 16, W - pad, foot_y - 16], fill=LINE, width=1)
    d.text((pad, foot_y), 'epimome.cn', font=f_small, fill=GOLD)
    # 种马图例
    lx = pad + 118
    for label, col in (('エピファネイア', GOLD), ('エフフォーリア', (61, 111, 134))):
        d.ellipse([lx, foot_y + 7, lx + 10, foot_y + 17], fill=col)
        d.text((lx + 15, foot_y), label, font=f_small, fill=MUTED)
        lx += 15 + tw(label, f_small) + 22
    note = '数据来源 netkeiba.com · 仅供学习交流'
    d.text((W - pad - tw(note, f_small), foot_y), note, font=f_small, fill=MUTED)

    os.makedirs(WEEK_IMG_DIR, exist_ok=True)
    latest = os.path.join(WEEK_IMG_DIR, 'latest.png')
    week_file = os.path.join(WEEK_IMG_DIR, f'{mon.isoformat()}.png')
    daily_file = os.path.join(WEEK_IMG_DIR, f'{now.date().isoformat()}.png')
    def _save(path):
        # Windows 上刚写完的文件可能被杀毒/索引短暂占用，重试几次
        for attempt in range(3):
            try:
                img.save(path, optimize=True)
                return True
            except Exception as e:
                if attempt == 2:
                    print(f'图片保存失败（{os.path.basename(path)}）：{e}', flush=True)
                    return False
                time.sleep(0.6)
        return False

    if save_latest and rows:
        _save(latest)
    _save(week_file)
    _save(daily_file)  # 每天一张快照，不会被后续更新覆盖
    # 清理 60 天前的日图，避免仓库无限变大
    for p in glob.glob(os.path.join(WEEK_IMG_DIR, '*.png')):
        name = os.path.basename(p)
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}\.png', name):
            try:
                d = datetime.date.fromisoformat(name[:-4])
                if (now_real.date() - d).days > 60:
                    os.remove(p)
            except Exception:
                pass
    print(f'已生成出赛表图片 {daily_file}（{len(rows)} 条）', flush=True)

    # 周一/周二：额外重生成上周图片，确保周日结果进入图片；
    # 若本周还没有比赛，就让 latest 指向上周（避免空图覆盖）
    if ref_date is None and now_real.weekday() in (0, 1):
        prev = now_real - datetime.timedelta(days=now_real.weekday() + 1)
        try:
            make_week_image(runners, ref_date=prev, save_latest=(len(rows) == 0))
        except Exception:
            pass


def main():
    t0 = time.time()
    os.makedirs(PHOTO_DIR, exist_ok=True)
    ped_map = load_old_ped()
    all_records = []
    for sire, sire_id in SIRES.items():
        print(f'== {sire} ({SIRES_EN[sire]}) ==', flush=True)
        horses = scrape_list(sire_id)
        print(f'  抓取详情+血统+照片 {len(horses)} 匹...', flush=True)

        items = list(horses.items())
        detail_map = {}
        done = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(scrape_horse, h['horse_id'], ped_map, name, h['sex']): name for name, h in items}
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    detail_map[name] = fut.result()
                except Exception:
                    detail_map[name] = {}
                done += 1
                if done % 50 == 0:
                    print(f'    {done}/{len(items)}', flush=True)
                time.sleep(DELAY / WORKERS)

        for name, h in items:
            det = detail_map.get(name, {})
            all_records.append({
                'name': name,
                'id': h['horse_id'],
                'en': det.get('en'),
                'dam': h['dam'] or None,
                'bd': det.get('bd') or h['birth_year'] or None,
                'sex': h['sex'] or None,
                'color': det.get('color'),
                'bms': h['bms'] or None,
                'farm': h['breeder'] or None,
                'owner': h['owner'] or None,
                'trainer': h['trainer'] or None,
                'raise': det.get('raise'),
                'auction': det.get('auction'),
                'rec': det.get('rec'),
                'status': det.get('status'),
                'photo': det.get('photo'),
                'ped': det.get('ped'),
                'year': parse_year(h['birth_year']),
                'prize': parse_prize(h['prize']),
                'races': det.get('races', []),
                'sire': sire,
                'sireEn': SIRES_EN[sire],
            })

    print(f'总计 {len(all_records)} 匹, 用时 {time.time() - t0:.0f}s', flush=True)
    if len(all_records) < MIN_RECORDS:
        sys.exit(f'数据量异常({len(all_records)} < {MIN_RECORDS})，放弃更新 data.js')

    # 血统/战绩拆成每匹马一个小文件（详情页按需加载，首屏 data.js 从 7MB 降到约 1MB）
    write_detail_files(all_records)
    print(f'已写入 {DETAIL_DIR}/（{len(all_records)} 个文件）', flush=True)

    slim = [{k: v for k, v in h.items() if k not in ('ped', 'races')} for h in all_records]
    js = '// 本文件由 scrape_and_build.py 自动生成\nconst 产驹数据 = ' + \
        json.dumps(slim, ensure_ascii=False) + ';\n'
    with open('data.js', 'w', encoding='utf-8') as f:
        f.write(js)
    print(f'已写入 data.js（{os.path.getsize("data.js")/1024/1024:.2f} MB）', flush=True)

    # 母父数据集：エピファネイア 的女儿所生的产驹（netkeiba 没有母父一览，走繁殖牝馬页）
    bms_records = scrape_bms(ped_map)
    if bms_records:
        write_detail_files(bms_records)
        slim_bms = [{k: v for k, v in h.items() if k not in ('ped', 'races')} for h in bms_records]
        with open('bms.js', 'w', encoding='utf-8') as f:
            f.write('// 本文件由 scrape_and_build.py 自动生成\nconst 母父产驹 = ' +
                    json.dumps(slim_bms, ensure_ascii=False) + ';\n')
        print(f'已写入 bms.js（{len(bms_records)} 匹）', flush=True)
    else:
        print('母父数据为空，保留旧的 bms.js', flush=True)

    if bms_records:
        add_update_entry(f'更新产驹数据（{len(all_records)}匹 · 母父{len(bms_records)}匹）')
    else:
        update_changelog(len(all_records))
    write_stats(all_records)
    bump_asset_version()
    tw = scrape_thisweek()
    if len(tw) >= MIN_THISWEEK:
        tw = merge_thisweek(tw, load_thisweek())
        tw = fill_results(tw)
        tw = dedupe_thisweek(tw)
        write_thisweek(tw)
        try:
            make_week_image(tw)
        except Exception as e:
            print(f'出赛表图片生成失败（不影响数据）：{e}', flush=True)
    else:
        print('所有页面明确无出赛，保留旧数据', flush=True)


if __name__ == '__main__':
    main()
