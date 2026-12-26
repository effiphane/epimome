"""One read-only request per list. No raw responses, URLs or credentials in logs."""
import re
import time
import requests
from bs4 import BeautifulSoup
from scrape_and_build import HEADERS, SIRES, NETKEIBA_COOKIE, decode_page, explicit_empty


def inspect_page(response, weekly):
    soup = BeautifulSoup(decode_page(response), 'html.parser')
    login = bool(soup.select_one('input[type=password]'))
    premium = bool(soup.select_one('.EntryHorseList_premium'))
    table = soup.select_one('table.horse_list_table')
    rows = table.select('tr') if table else []
    links = soup.select('a[href*="/horse/"]')
    if weekly:
        candidates = soup.select('section.EntryHorseList_Block section.EntryHorseList_RaceBlock li a.EntryHorseList_HorseName')
    else:
        cells = [row.find_all('td') for row in rows[1:]]
        candidates = [c[1].find('a') for c in cells if len(c) >= 10]
    count = sum(bool(a and re.search(r'/horse/\d+/', a.get('href', ''))) for a in candidates)
    empty = weekly and not count and explicit_empty(soup)
    print(f'HTTP={response.status_code} bytes={len(response.content)} login={login} premium={premium} '
          f'table={bool(table)} rows={len(rows)} horse_links={len(links)} parsed={count} empty={empty}', flush=True)
    return response.status_code == 200 and (count > 0 or empty)


def main():
    headers = dict(HEADERS)
    if NETKEIBA_COOKIE:
        headers['Cookie'] = NETKEIBA_COOKIE
    print('credential_configured=', bool(NETKEIBA_COOKIE))
    ok = True
    for sire in SIRES.values():
        for kind, path in [('list', f'/horse/list.html?sire_id={sire}&range=all&page=1'),
                           ('central', f'/sire/thisweek/{sire}/?type=1'),
                           ('regional', f'/sire/thisweek/{sire}/?type=2')]:
            print(sire, kind, flush=True)
            try:
                r = requests.get('https://db.netkeiba.com' + path, headers=headers,
                                 allow_redirects=False, timeout=15)
                if r.status_code in (401, 403, 429):
                    print('HTTP=', r.status_code, 'stopped')
                    return 1
                ok = inspect_page(r, kind != 'list') and ok
            except Exception as exc:
                print('error_type=', type(exc).__name__)
                ok = False
            time.sleep(2)
    return int(not ok)


if __name__ == '__main__':
    raise SystemExit(main())
