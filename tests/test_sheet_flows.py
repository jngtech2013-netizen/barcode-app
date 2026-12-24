"""같은 컨테이너 번호가 여러 건('기타' 예외)일 때 시트 쓰기 흐름 검증.

실제 Google Sheets 대신 메모리 상의 가짜 스프레드시트로 utils의 쓰기 함수를 돌려,
선적완료(백업+삭제) → 복구 정리 → 백업 이동 → 삭제가 '그 한 건'만 건드리는지 확인한다.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gspread
import pandas as pd
import pytest

import utils
from utils import SHEET_HEADERS, BACKUP_PREFIX, KST, MAIN_SHEET_NAME


class FakeWorksheet:
    def __init__(self, title, rows=None):
        self.title = title
        self.id = id(self)
        self.rows = [list(r) for r in (rows or [])]

    # USER_ENTERED의 "'0123" → 시트에는 텍스트 0123으로 보이는 동작 흉내
    @staticmethod
    def _cell(v):
        s = '' if v is None else str(v)
        return s[1:] if s.startswith("'") else s

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def col_values(self, col):
        return [r[col - 1] if len(r) >= col else '' for r in self.rows]

    clear_calls = 0

    def clear(self):
        self.clear_calls += 1
        self.rows = []

    def update(self, rng, values, value_input_option=None):
        m = re.match(r'[A-Z]+(\d+)', rng)
        start = int(m.group(1)) - 1
        for offset, row in enumerate(values):
            i = start + offset
            while len(self.rows) <= i:
                self.rows.append([])
            self.rows[i] = [self._cell(v) for v in row]

    def update_cell(self, r, c, v):
        row = self.rows[r - 1]
        while len(row) < c:
            row.append('')
        row[c - 1] = self._cell(v)

    def append_row(self, row, value_input_option=None):
        self.rows.append([self._cell(v) for v in row])

    def append_rows(self, rows, value_input_option=None):
        for r in rows:
            self.append_row(r)

    def delete_rows(self, n):
        del self.rows[n - 1]


class FakeSpreadsheet:
    def __init__(self):
        self.sheets = {}

    def add(self, title, rows=None):
        ws = FakeWorksheet(title, rows)
        self.sheets[title] = ws
        return ws

    def worksheet(self, title):
        if title not in self.sheets:
            raise gspread.exceptions.WorksheetNotFound(title)
        return self.sheets[title]

    def worksheets(self):
        return list(self.sheets.values())

    def add_worksheet(self, title, rows=None, cols=None):
        return self.add(title, [])

    def del_worksheet(self, ws):
        self.sheets.pop(ws.title, None)


@pytest.fixture
def ss(monkeypatch):
    sp = FakeSpreadsheet()
    monkeypatch.setattr(utils, 'connect_to_gsheet', lambda: sp)
    monkeypatch.setattr(utils, 'get_stable_worksheet', lambda title: sp.worksheet(title))
    monkeypatch.setattr(utils, 'get_worksheets_map', lambda spreadsheet=None: dict(sp.sheets))
    monkeypatch.setattr(utils, 'ensure_text_format', lambda *a, **k: None)
    monkeypatch.setattr(utils, 'ensure_sheet_headers', lambda *a, **k: None)
    monkeypatch.setattr(utils, 'invalidate_sheet_caches', lambda: None)
    monkeypatch.setattr(utils, 'log_change', lambda *a, **k: None)
    return sp


CNO = 'ABCU1234560'
OTHER = {'컨테이너 번호': CNO, '출고처': '기타', '피트수': '40', '씰 번호': '',
         '상태': '선적중', '등록일시': pd.Timestamp('2026-07-30 09:00:12'),
         '완료일시': None, '위치': '1'}
VIETNAM = {'컨테이너 번호': CNO, '출고처': '베트남', '피트수': '40', '씰 번호': '0123',
           '상태': '선적중', '등록일시': pd.Timestamp('2026-07-30 13:00:45'),
           '완료일시': None, '위치': '3'}
NEIGHBOR = {'컨테이너 번호': 'MSCU1234566', '출고처': '박닌', '피트수': '20', '씰 번호': '',
            '상태': '선적중', '등록일시': pd.Timestamp('2026-07-30 10:00:00'),
            '완료일시': None, '위치': '2'}


def _sheet_row(item):
    out = []
    for h in SHEET_HEADERS:
        v = item.get(h)
        if isinstance(v, pd.Timestamp):
            v = v.strftime('%Y-%m-%d %H:%M:%S')
        out.append('' if v is None else str(v))
    return out


def _main(sp):
    return sp.add(MAIN_SHEET_NAME, [SHEET_HEADERS, _sheet_row(OTHER), _sheet_row(NEIGHBOR), _sheet_row(VIETNAM)])


def _dests(ws):
    vals = ws.get_all_values()
    i = vals[0].index('출고처')
    return sorted(r[i] for r in vals[1:])


def _completed(item, when='2026-07-30 15:00:00'):
    done = dict(item)
    done['상태'] = '선적완료'
    done['완료일시'] = pd.Timestamp(when)
    return done


def _today_names():
    from datetime import datetime
    today = datetime.now(KST).date()
    return f"{BACKUP_PREFIX}{today.isoformat()}", f"{BACKUP_PREFIX}{today.strftime('%Y-%m')}"


# --- 선적완료: 체크한 그 건만 백업되고 메인 시트에서 그 줄만 지워진다 ---
def test_complete_one_keeps_other_registration_in_main(ss):
    main = _main(ss)
    ok, _ = utils.backup_data_to_new_sheet([_completed(VIETNAM)])
    assert ok
    ok, _ = utils.delete_row_from_gsheet(VIETNAM, missing_ok=True)
    assert ok
    assert _dests(main) == ['기타', '박닌']  # 기타 줄은 남아 있다
    daily, monthly = _today_names()
    assert _dests(ss.worksheet(daily)) == ['베트남']
    assert _dests(ss.worksheet(monthly)) == ['베트남']


def test_complete_both_keeps_two_records_in_backup(ss):
    _main(ss)
    for item in (VIETNAM, OTHER):  # 순서와 무관하게 2건 모두 남아야 한다
        ok, overwritten = utils.backup_data_to_new_sheet([_completed(item)])
        assert ok and overwritten == []
        assert utils.delete_row_from_gsheet(item, missing_ok=True)[0]
    daily, monthly = _today_names()
    assert _dests(ss.worksheet(daily)) == ['기타', '베트남']
    assert _dests(ss.worksheet(monthly)) == ['기타', '베트남']
    assert _dests(ss.worksheet(MAIN_SHEET_NAME)) == ['박닌']


def test_same_minute_registrations_stay_separate(ss):
    # 실제 발생 사례 재현: 기타 08:20:23, 베트남 08:20:31 (같은 분)
    other = {**OTHER, '등록일시': pd.Timestamp('2026-12-25 08:20:23.4'), '위치': '9'}
    viet = {**VIETNAM, '등록일시': pd.Timestamp('2026-12-25 08:20:31.7'), '위치': '8'}
    main = ss.add(MAIN_SHEET_NAME, [SHEET_HEADERS, _sheet_row(other), _sheet_row(viet)])
    # 시트는 '8:20:23'처럼 시(hour) 앞 0 없이 보여준다
    for r in main.rows[1:]:
        r[5] = r[5].replace(' 08:', ' 8:')
    # 베트남 먼저 완료 → 메인에서 베트남 줄만 빠져야 한다
    utils.backup_data_to_new_sheet([_completed(viet, '2026-12-25 08:20:49')])
    assert utils.delete_row_from_gsheet(viet, missing_ok=True)[0]
    assert _dests(main) == ['기타']
    ok, overwritten = utils.backup_data_to_new_sheet([_completed(other, '2026-12-25 08:20:55')])
    assert ok and overwritten == []
    daily, monthly = _today_names()
    assert _dests(ss.worksheet(daily)) == ['기타', '베트남']
    assert _dests(ss.worksheet(monthly)) == ['기타', '베트남']


def test_daily_backup_appends_without_rewrite_when_no_overlap(ss):
    # 겹치는 건이 없으면 일별 시트를 지우고 다시 쓰지 않는다 (동시 완료 시 유실 방지)
    _main(ss)
    utils.backup_data_to_new_sheet([_completed(NEIGHBOR)])
    daily, monthly = _today_names()
    ws = ss.worksheet(daily)
    # 다른 기기가 그 사이 추가한 행을 흉내: 이 기기가 다시 읽기 전 시트에 직접 추가
    ws.append_row(_sheet_row(_completed(OTHER)))
    utils.backup_data_to_new_sheet([_completed(VIETNAM)])
    assert ws.clear_calls == 0
    assert _dests(ws) == ['기타', '박닌', '베트남']


def test_concurrent_completion_keeps_both_rows(ss):
    # 두 기기가 같은 시트를 '읽은 직후' 각자 쓰는 상황: 둘 다 덧붙이기라 서로 지우지 않는다
    _main(ss)
    utils.backup_data_to_new_sheet([_completed(NEIGHBOR)])  # 시트 생성
    daily, _ = _today_names()
    ws = ss.worksheet(daily)
    stale = ws.get_all_values()  # 두 기기가 동시에 읽은 시점의 값
    orig = ws.get_all_values
    calls = {'n': 0}

    def stale_read():
        calls['n'] += 1
        return [list(r) for r in stale]
    ws.get_all_values = stale_read
    utils.backup_data_to_new_sheet([_completed(OTHER)])
    utils.backup_data_to_new_sheet([_completed(VIETNAM)])
    ws.get_all_values = orig
    assert calls['n'] == 2
    assert _dests(ws) == ['기타', '박닌', '베트남']


def test_rebackup_same_registration_overwrites_not_duplicates(ss):
    _main(ss)
    utils.backup_data_to_new_sheet([_completed(VIETNAM, '2026-07-30 15:00:00')])
    ok, overwritten = utils.backup_data_to_new_sheet([_completed(VIETNAM, '2026-07-30 16:00:00')])
    assert ok and overwritten == [CNO]
    daily, _ = _today_names()
    assert _dests(ss.worksheet(daily)) == ['베트남']


def test_delete_missing_row_ok_when_allowed(ss):
    _main(ss)
    gone = dict(VIETNAM, 등록일시=pd.Timestamp('2026-07-29 08:00:00'))
    assert utils.delete_row_from_gsheet(gone, missing_ok=True)[0]
    assert not utils.delete_row_from_gsheet(gone)[0]
    assert len(ss.worksheet(MAIN_SHEET_NAME).get_all_values()) == 4  # 아무것도 안 지워짐


# --- 관리 페이지 삭제/수정: 선택한 그 건만 ---
def test_manual_delete_removes_only_selected_registration(ss):
    main = _main(ss)
    assert utils.delete_row_from_gsheet(OTHER)[0]
    assert _dests(main) == ['박닌', '베트남']


def test_update_row_changes_only_that_registration(ss):
    main = _main(ss)
    edited = {**VIETNAM, '씰 번호': 'S9', '위치': '5'}
    assert utils.update_row_in_gsheet(edited)[0]
    vals = main.get_all_values()
    seal, pos, dest = (vals[0].index(h) for h in ('씰 번호', '위치', '출고처'))
    by_dest = {r[dest]: r for r in vals[1:]}
    assert by_dest['베트남'][seal] == 'S9' and by_dest['베트남'][pos] == '5'
    assert by_dest['기타'][seal] == '' and by_dest['기타'][pos] == '1'


# --- 복구/되돌리기 후 백업 정리: 복구한 그 건만 백업에서 빠진다 ---
def test_recovery_cleanup_deletes_only_recovered_registration(ss):
    _main(ss)
    utils.backup_data_to_new_sheet([_completed(OTHER), _completed(VIETNAM)])
    daily, monthly = _today_names()
    # 복구 화면은 백업 시트의 문자열 값을 쓰고, 등록일시를 Timestamp로 바꿔 넘긴다
    recovered = {**_sheet_row_dict(ss.worksheet(daily), '기타')}
    recovered['등록일시'] = pd.to_datetime(recovered['등록일시'])
    ok, deleted = utils.delete_from_backup_sheets([recovered], daily)
    assert ok and deleted == 2  # 일별 1 + 월별 1
    assert _dests(ss.worksheet(daily)) == ['베트남']
    assert _dests(ss.worksheet(monthly)) == ['베트남']


def test_recovery_edit_updates_only_that_backup_row(ss):
    _main(ss)
    utils.backup_data_to_new_sheet([_completed(OTHER), _completed(VIETNAM)])
    daily, monthly = _today_names()
    row = _sheet_row_dict(ss.worksheet(daily), '베트남')
    row['피트수'] = '20'
    assert utils.update_row_in_backup_sheets(row, daily)[0]
    for name in (daily, monthly):
        d = {r['출고처']: r for r in _records(ss.worksheet(name))}
        assert d['베트남']['피트수'] == '20' and d['기타']['피트수'] == '40'


# --- 백업 이동: 선택한 그 건만 옮긴다 ---
def test_move_only_selected_registration_same_month(ss):
    src = f"{BACKUP_PREFIX}2026-07-30"
    rows = [SHEET_HEADERS, _sheet_row(_completed(OTHER)), _sheet_row(_completed(VIETNAM))]
    ss.add(src, rows)
    ss.add(f"{BACKUP_PREFIX}2026-07", rows)
    # 이동 화면은 시트 값(문자열) 그대로 넘긴다
    pick = _sheet_row_dict(ss.worksheet(src), '베트남')
    ok, moved = utils.move_containers_between_backup_sheets([pick], src, '2026-07-29', True)
    assert ok and moved == 1
    assert _dests(ss.worksheet(src)) == ['기타']
    assert _dests(ss.worksheet(f"{BACKUP_PREFIX}2026-07-29")) == ['베트남']
    monthly = {r['출고처']: r for r in _records(ss.worksheet(f"{BACKUP_PREFIX}2026-07"))}
    assert monthly['베트남']['완료일시'] == '2026-07-29 00:00:00'
    assert monthly['기타']['완료일시'] == '2026-07-30 15:00:00'  # 기타는 그대로


def test_move_only_selected_registration_other_month(ss):
    src = f"{BACKUP_PREFIX}2026-08-01"
    rows = [SHEET_HEADERS, _sheet_row(_completed(OTHER)), _sheet_row(_completed(VIETNAM))]
    ss.add(src, rows)
    ss.add(f"{BACKUP_PREFIX}2026-08", rows)
    pick = _sheet_row_dict(ss.worksheet(src), '기타')
    ok, moved = utils.move_containers_between_backup_sheets([pick], src, '2026-07-31', False)
    assert ok and moved == 1
    assert _dests(ss.worksheet(f"{BACKUP_PREFIX}2026-08")) == ['베트남']
    assert _dests(ss.worksheet(f"{BACKUP_PREFIX}2026-07")) == ['기타']
    assert _dests(ss.worksheet(f"{BACKUP_PREFIX}2026-07-31")) == ['기타']


def _records(ws):
    vals = ws.get_all_values()
    return [dict(zip(vals[0], r)) for r in vals[1:]]


def _sheet_row_dict(ws, dest):
    return next(r for r in _records(ws) if r['출고처'] == dest)
