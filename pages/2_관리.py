import streamlit as st
import pandas as pd
from datetime import datetime, timezone, timedelta
from utils import (
    SHEET_HEADERS,
    load_data_from_gsheet,
    add_row_to_gsheet,
    add_rows_to_gsheet_batch,
    update_row_in_gsheet,
    update_row_in_backup_sheets,
    backup_data_to_new_sheet,
    delete_row_from_gsheet,
    container_key,
    registered_at_key,
    delete_from_backup_sheets,
    cleanup_old_daily_sheets,
    archive_log_sheet,
    move_containers_between_backup_sheets,
    log_change,
    connect_to_gsheet,
    get_worksheets_map,
    get_sheet_values_cached,
    BACKUP_PREFIX,
    RESTORE_SLOT,
    get_destinations,
    apply_sidebar_style,
    render_app_title,
    filter_backup_sheets,
    button_marker
)

st.set_page_config(page_title="관리 페이지", layout="wide", initial_sidebar_state="expanded")

apply_sidebar_style('label, p { font-size: 15px !important; } [data-testid="stForm"] *, .st-key-edit_selector *, .st-key-edit_meta * { font-size: 17px !important; }')

if 'container_list' not in st.session_state:
    st.session_state.container_list = load_data_from_gsheet()

render_app_title()


@st.dialog("컨테이너 삭제 확인")
def confirm_delete_dialog(item):
    """item 한 건만 삭제한다. 같은 번호의 다른 등록 건('기타' 예외)은 남긴다."""
    container_no = item.get('컨테이너 번호')
    st.warning(f"'{container_no}' 컨테이너를 영구적으로 삭제합니다. 이 작업은 되돌릴 수 없습니다.")
    c1, c2 = st.columns(2)
    with c1:
        button_marker("danger")
        if st.button("🗑️ 삭제", use_container_width=True):
            ok, msg = delete_row_from_gsheet(item)
            if ok:
                key = container_key(item)
                st.session_state.container_list = [
                    c for c in st.session_state.container_list if container_key(c) != key
                ]
                st.session_state["delete_result_msg"] = ("success", f"'{container_no}' 컨테이너 정보가 삭제되었습니다.")
            else:
                st.session_state["delete_result_msg"] = ("error", f"삭제 실패: {msg}")
            st.rerun()
    with c2:
        button_marker("neutral")
        if st.button("취소", use_container_width=True):
            st.rerun()


@st.dialog("⚠️ 출고처 미정")
def undecided_block_dialog(container_no):
    """출고처가 미정인 컨테이너의 선적완료(백업)를 막고 안내하는 팝업."""
    st.warning(
        f"**{container_no}** 의 출고처가 '미정'입니다.\n\n"
        f"출고처를 먼저 지정해야 선적완료(백업)할 수 있습니다."
    )
    button_marker("primary")
    if st.button("확인", use_container_width=True):
        st.rerun()


def mgmt_complete_and_backup(updated_data):
    """선적완료된 컨테이너를 일별/월별 백업으로 옮기고 메인 시트·목록에서 제거한다.

    반환: (성공여부, 실패 시 오류 메시지 / 성공 시 백업에서 덮어쓴 번호 목록)"""
    cno = updated_data.get('컨테이너 번호')
    key = container_key(updated_data)  # 등록일시는 수정 폼에서 바뀌지 않으므로 원본과 같은 키
    with st.spinner('선적완료 백업 처리 중...'):
        bok, bres = backup_data_to_new_sheet([updated_data])
        # 같은 번호의 다른 등록 건은 남기고 이 행만 지운다 (이미 없으면 성공으로 본다)
        dok, dres = delete_row_from_gsheet(updated_data, missing_ok=True) if bok else (False, bres)
    if not (bok and dok):
        return False, (bres if not bok else dres)
    idx = next((i for i, c in enumerate(st.session_state.container_list)
                if container_key(c) == key), None)
    if idx is not None:
        st.session_state.container_list.pop(idx)
    today_str = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    st.session_state['mgmt_last_completed'] = {
        'item': updated_data, 'backup_sheet': f"{BACKUP_PREFIX}{today_str}"
    }
    log_change(f"관리 페이지 선적완료 백업: {cno}")
    return True, bres


def mgmt_undo_last_completed():
    """관리 페이지에서 방금 선적완료(백업)한 컨테이너를 백업에서 빼내 다시 선적중으로 되돌린다."""
    snap = st.session_state.get('mgmt_last_completed')
    if not snap:
        return False, "되돌릴 선적완료 항목이 없습니다."
    item = snap['item']
    cno = item.get('컨테이너 번호')
    pos = str(item.get('위치') or '').strip()
    # 같은 번호라도 다른 등록 건('기타' 예외)이 목록에 있는 건 괜찮다 — 같은 건만 막는다.
    if any(container_key(c) == container_key(item) for c in st.session_state.container_list):
        st.session_state.pop('mgmt_last_completed', None)
        return False, "이미 목록에 있어 되돌릴 수 없습니다."
    positions = [str(i) for i in range(1, 10)]
    occupied = {
        str(c.get('위치') or '').strip()
        for c in st.session_state.container_list if c.get('상태') == '선적중'
    }
    note = None
    restore = dict(item)
    restore['상태'] = '선적중'
    restore['완료일시'] = None
    if pos in positions and pos in occupied:
        # 원래 위치가 차있으면 차단하지 않고 위치 없이 복원한다.
        # → 등록 페이지 슬롯엔 안 보이고 관리 페이지 목록에서만 보인다.
        restore['위치'] = ''
        note = (f"'{cno}' 선적완료를 되돌렸습니다. 위치 {pos}이(가) 사용 중이라 "
                f"위치 없이 복원했습니다 — 관리 페이지 목록에서 확인 후 위치를 지정하세요.")
    with st.spinner(f"'{cno}' 되돌리는 중..."):
        ok, msg = add_row_to_gsheet(restore)
        if not ok:
            return False, msg
        delete_from_backup_sheets([item], snap['backup_sheet'])  # 백업 중복 제거(베스트에포트)
    st.session_state.container_list.append(restore)
    st.session_state.pop('mgmt_last_completed', None)
    log_change(f"관리 페이지 선적완료 되돌리기: {cno} (위치 {restore.get('위치') or '없음'})")
    return True, note


@st.dialog("✏️ 복구 컨테이너 정보 수정")
def edit_recovery_container_dialog(row_data, source_sheet_name):
    """복구 테이블의 ✏️ 칸을 체크했을 때 뜨는 수정 팝업.
    출고처/피트수/씰번호/상태를 고쳐 원본 백업 시트(일별+월별)에 바로 반영한다."""
    container_no = row_data.get('컨테이너 번호')
    st.markdown(f"**{container_no}**")
    st.caption(f"백업 시트: {source_sheet_name}")

    dest_options = get_destinations()
    current_dest = row_data.get('출고처', '') if pd.notna(row_data.get('출고처')) else ''
    if current_dest and current_dest not in dest_options:
        dest_options = [current_dest] + dest_options
    new_dest = st.radio("출고처", options=dest_options,
                        index=dest_options.index(current_dest) if current_dest in dest_options else 0,
                        horizontal=True)

    feet_options = ['40', '20']
    cur_feet = str(row_data.get('피트수', '40'))
    new_feet = st.radio("피트수", options=feet_options,
                        index=feet_options.index(cur_feet) if cur_feet in feet_options else 0,
                        horizontal=True)

    seal_val = row_data.get('씰 번호')
    seal_default = '' if seal_val is None or (isinstance(seal_val, float) and pd.isna(seal_val)) else str(seal_val)
    new_seal = st.text_input("씰 번호", value=seal_default)

    status_options = ['선적중', '선적완료']
    cur_status = row_data.get('상태', '선적중') or '선적중'
    new_status = st.radio("상태", options=status_options,
                          index=status_options.index(cur_status) if cur_status in status_options else 0,
                          horizontal=True)

    button_marker("primary")
    if st.button("💾 저장", use_container_width=True):
        updated = dict(row_data)
        updated.update({'출고처': new_dest, '피트수': new_feet, '씰 번호': str(new_seal), '상태': new_status})
        # 상태에 따른 완료일시 처리 (선적완료로 바뀌고 완료일시가 없으면 현재 시각 기록)
        if new_status == '선적완료':
            if cur_status != '선적완료' or not str(updated.get('완료일시') or '').strip():
                kst_now = datetime.now(timezone(timedelta(hours=9))).replace(tzinfo=None)
                updated['완료일시'] = kst_now.strftime('%Y-%m-%d %H:%M:%S')
        else:
            updated['완료일시'] = ''
        with st.spinner('백업 시트에 수정사항을 저장하는 중...'):
            ok, msg = update_row_in_backup_sheets(updated, source_sheet_name)
        if ok:
            st.session_state["recovery_edit_msg"] = ("success", f"'{container_no}' 정보가 백업 시트에 수정되었습니다.")
            st.rerun()
        else:
            st.error(f"수정 실패: {msg}")


st.markdown("#### ✏️ 데이터 수정 및 삭제")

_del_result = st.session_state.pop("delete_result_msg", None)
if _del_result:
    getattr(st, _del_result[0])(_del_result[1])
_mgmt_msg = st.session_state.pop("mgmt_action_msg", None)
if _mgmt_msg:
    getattr(st, _mgmt_msg[0])(_mgmt_msg[1])

if st.session_state.container_list:
    # 같은 번호가 여러 줄이면('기타' 예외) 출고처·등록일시를 붙여 구분한다.
    _nos = [c.get('컨테이너 번호', '') for c in st.session_state.container_list]
    _edit_labels = [
        f"{no} ({c.get('출고처') or '-'}, 등록 {registered_at_key(c.get('등록일시')) or '-'})"
        if _nos.count(no) > 1 else no
        for no, c in zip(_nos, st.session_state.container_list)
    ]
    selected_label = st.selectbox("수정 또는 삭제할 컨테이너를 선택하세요:", _edit_labels, key="edit_selector")
    selected_idx = _edit_labels.index(selected_label) if selected_label in _edit_labels else -1
    selected_data = st.session_state.container_list[selected_idx] if selected_idx >= 0 else None
    selected_for_edit = selected_data.get('컨테이너 번호') if selected_data else None
    selected_key = container_key(selected_data) if selected_data else None

    if selected_data:
        registration_time = selected_data.get('등록일시')
        completion_time = selected_data.get('완료일시')
        with st.container(key="edit_meta"):
            if registration_time and pd.notna(registration_time):
                st.info(f"등록일시: {pd.to_datetime(registration_time).strftime('%Y-%m-%d %H:%M')}")
            if completion_time and pd.notna(completion_time):
                st.info(f"완료일시: {pd.to_datetime(completion_time).strftime('%Y-%m-%d %H:%M')}")

        with st.form(key=f"edit_form_{selected_label}"):
            st.write(f"**'{selected_for_edit}' 정보 수정**")
            _positions = [str(i) for i in range(1, 10)]
            cur_pos = str(selected_data.get('위치') or '').strip()
            # 복원 슬롯(개별 복원) 컨테이너는 '복원' 유지 옵션을 함께 보여준다
            _pos_options = _positions + [RESTORE_SLOT] if cur_pos == RESTORE_SLOT else _positions
            cur_pos_idx = _pos_options.index(cur_pos) if cur_pos in _pos_options else 0
            new_position = st.radio("위치 수정", options=_pos_options, index=cur_pos_idx, horizontal=True)
            dest_options = get_destinations()
            current_dest = selected_data.get('출고처', '')
            # 설정에서 삭제된 출고처라도 기존 값이 보이도록 목록 앞에 추가
            if current_dest and current_dest not in dest_options:
                dest_options = [current_dest] + dest_options
            current_dest_idx = dest_options.index(current_dest) if current_dest in dest_options else 0
            new_dest = st.radio("출고처 수정", options=dest_options, index=current_dest_idx, horizontal=True)
            feet_options = ['40', '20']
            current_feet_idx = feet_options.index(str(selected_data.get('피트수', '40')))
            new_feet = st.radio("피트수 수정", options=feet_options, index=current_feet_idx, horizontal=True)
            _seal_val = selected_data.get('씰 번호')
            _seal_default = '' if _seal_val is None or (isinstance(_seal_val, float) and pd.isna(_seal_val)) or str(_seal_val).strip().lower() == 'nan' else str(_seal_val)
            new_seal = st.text_input("씰 번호 수정", value=_seal_default)
            status_options = ['선적중', '선적완료']
            current_status = selected_data.get('상태', '선적중')
            current_status_idx = status_options.index(current_status)
            new_status = st.radio("상태 변경", options=status_options, index=current_status_idx, horizontal=True)

            button_marker("primary")
            save_clicked = st.form_submit_button("💾 수정사항 저장", use_container_width=True)

            # 방금 선적완료(백업)한 컨테이너 되돌리기 — 수정사항 저장 바로 아래
            _mgmt_snap = st.session_state.get('mgmt_last_completed')
            _mgmt_undo_label = (f"↩️ 방금 선적완료 되돌리기 ({_mgmt_snap['item'].get('컨테이너 번호')})"
                                if _mgmt_snap else "↩️ 되돌리기 (최근 선적완료 없음)")
            button_marker("neutral")
            undo_clicked = st.form_submit_button(_mgmt_undo_label, use_container_width=True, disabled=not _mgmt_snap)

            st.markdown("""
            <div style="background-color:#FCE4EC; color:#AD1457; padding:8px 12px; border-radius:6px; font-size:14px; margin-bottom:6px;">
                ⚠️ 아래 버튼은 데이터를 영구적으로 삭제합니다. 삭제 시 복구할 수 없습니다.
            </div>
            """, unsafe_allow_html=True)
            button_marker("danger")
            delete_clicked = st.form_submit_button("🗑️ 이 컨테이너 삭제", use_container_width=True)

        if save_clicked:
            new_pos_val = new_position
            # 선적중으로 둘 경우, 다른 선적중 컨테이너가 점유한 위치로는 옮길 수 없다.
            occupied = {
                str(c.get('위치') or '').strip()
                for c in st.session_state.container_list
                if c.get('상태') == '선적중' and container_key(c) != selected_key
            }
            if new_status == '선적중' and new_pos_val and new_pos_val != RESTORE_SLOT and new_pos_val in occupied:  # 복원 슬롯은 여러 개 허용
                st.error(f"위치 {new_pos_val}은(는) 이미 사용 중입니다. 다른 위치를 선택하세요.")
            elif new_status == '선적완료' and str(new_dest or '').strip() == '미정':
                undecided_block_dialog(selected_for_edit)
            else:
                updated_data = selected_data.copy()
                updated_data.update({
                    '위치': new_pos_val,
                    '출고처': new_dest,
                    '피트수': new_feet,
                    '씰 번호': str(new_seal),
                    '상태': new_status,
                })

                if new_status == '선적완료':
                    # 선적완료로 저장하면 일별/월별 백업 후 메인 시트·목록에서 제거 (등록 페이지와 동일)
                    if current_status == '선적중' or not pd.notna(selected_data.get('완료일시')):
                        aware_time = datetime.now(timezone(timedelta(hours=9)))
                        updated_data['완료일시'] = pd.to_datetime(aware_time.replace(tzinfo=None))
                    ok, res = mgmt_complete_and_backup(updated_data)
                    if ok:
                        # 같은 번호가 이미 백업에 있었으면 조용히 바뀌지 않도록 안내한다(로그에도 남는다).
                        note = " (기존 백업 기록을 덮어썼습니다)" if res else ""
                        st.session_state["mgmt_action_msg"] = ("success", f"'{selected_for_edit}' 선적완료 처리 후 백업했습니다.{note}")
                        st.rerun()
                    else:
                        st.error(f"선적완료 백업 실패: {res}")
                else:
                    updated_data['완료일시'] = None
                    ok, msg = update_row_in_gsheet(updated_data)
                    if ok:
                        st.session_state.container_list[selected_idx] = updated_data
                        st.success(f"'{selected_for_edit}'의 정보가 성공적으로 수정되었습니다.")
                        st.rerun()
                    else:
                        st.error(f"수정 실패: {msg}")

        if undo_clicked:
            _undo_cno = st.session_state.get('mgmt_last_completed', {}).get('item', {}).get('컨테이너 번호')
            ok, note = mgmt_undo_last_completed()
            if ok:
                if note:
                    st.session_state["mgmt_action_msg"] = ("warning", note)
                else:
                    st.session_state["mgmt_action_msg"] = ("success", f"'{_undo_cno}' 선적완료를 되돌렸습니다.")
                st.rerun()
            else:
                st.error(f"되돌리기 실패: {note}")

        if delete_clicked:
            confirm_delete_dialog(selected_data)
else:
    st.info("현재 데이터가 없습니다.")
    # 목록이 비어도(마지막 항목을 선적완료한 직후) 되돌리기는 가능하게 한다.
    _empty_snap = st.session_state.get('mgmt_last_completed')
    if _empty_snap:
        button_marker("neutral")
        if st.button(f"↩️ 방금 선적완료 되돌리기 ({_empty_snap['item'].get('컨테이너 번호')})",
                     use_container_width=True, key="mgmt_undo_btn_empty"):
            _undo_cno = _empty_snap['item'].get('컨테이너 번호')
            ok, note = mgmt_undo_last_completed()
            if ok:
                if note:
                    st.session_state["mgmt_action_msg"] = ("warning", note)
                else:
                    st.session_state["mgmt_action_msg"] = ("success", f"'{_undo_cno}' 선적완료를 되돌렸습니다.")
                st.rerun()
            else:
                st.error(f"되돌리기 실패: {note}")

st.divider()
st.markdown("#### ⬆️ 데이터 복구")
st.info("실수로 데이터를 초기화했거나 이전 데이터를 추가할 때 사용하세요.")

spreadsheet = connect_to_gsheet()
# 워크시트 목록은 세션에 캐시해 재사용한다. 위젯 조작으로 페이지가 재실행돼도
# 데이터를 바꾸지 않았으면 캐시를 그대로 써서 Sheets 읽기 요청을 아낀다.
# (쓰기 작업 시 utils가 invalidate_sheet_caches()로 캐시를 비워 최신값을 다시 읽음)
ws_by_title = get_worksheets_map(spreadsheet) if spreadsheet else {}
all_worksheet_titles = list(ws_by_title.keys())
if spreadsheet:
    all_sheets = all_worksheet_titles

    # 개선 3: 일별/월별 시트 분리 표시
    daily_sheets = filter_backup_sheets(all_sheets, "daily")
    monthly_sheets = filter_backup_sheets(all_sheets, "monthly")

    sheet_type = st.radio("백업 시트 유형", options=["일별", "월별"], horizontal=True)
    backup_sheets = daily_sheets if sheet_type == "일별" else monthly_sheets

    if not backup_sheets:
        st.warning(f"복구할 {sheet_type} 백업 시트가 없습니다.")
    else:
        selected_backup_sheet = st.selectbox(
            "복구할 백업 시트를 선택하세요:",
            backup_sheets,
            key="backup_sheet_selector"
        )

        if selected_backup_sheet:
            try:
                all_values = get_sheet_values_cached(selected_backup_sheet) or []

                if len(all_values) < 2:
                    st.info("선택한 백업 시트에는 데이터가 없습니다.")
                else:
                    headers = all_values[0]
                    data = all_values[1:]
                    df_backup = pd.DataFrame(data, columns=headers, dtype=str)

                    if '등록일시' not in df_backup.columns:
                        df_backup['등록일시'] = pd.NA
                    if '완료일시' not in df_backup.columns:
                        df_backup['완료일시'] = pd.NA

                    st.markdown("##### 📋 선택된 백업 시트 현황")
                    if '상태' in df_backup.columns:
                        status_counts = df_backup['상태'].value_counts()
                        pending_count = status_counts.get('선적중', 0)
                        completed_count = status_counts.get('선적완료', 0)
                        st.markdown(
                            f"""
                            <style>
                            .metric-card {{ padding: 1rem; border: 1px solid #DCDCDC; border-radius: 10px; text-align: center; margin-bottom: 10px; }}
                            .metric-value {{ font-size: 2.5rem; font-weight: bold; }}
                            .metric-label {{ font-size: 1rem; color: #555555; }}
                            .red-value {{ color: #FF4B4B; }}
                            .green-value {{ color: #28A745; }}
                            </style>
                            <div style="display:flex; gap:12px;">
                                <div style="flex:1"><div class="metric-card"><div class="metric-value red-value">{pending_count}</div><div class="metric-label">선적중</div></div></div>
                                <div style="flex:1"><div class="metric-card"><div class="metric-value green-value">{completed_count}</div><div class="metric-label">선적완료</div></div></div>
                            </div>
                            """, unsafe_allow_html=True
                        )

                    # 중복 체크는 세션 데이터(메인 시트와 동기화됨)로 — 매 렌더 전체 재읽기 방지
                    current_data = st.session_state.container_list
                    # 같은 번호라도 등록일시가 다른 실적('기타' 예외)은 복구 대상으로 보여준다.
                    existing_keys = {container_key(c) for c in current_data}
                    _in_list = [container_key(r) in existing_keys for r in df_backup.to_dict('records')]
                    recoverable_df = df_backup[[not x for x in _in_list]].copy()

                    if recoverable_df.empty:
                        st.success("백업 시트의 모든 데이터가 이미 현재 목록에 존재합니다.")
                    else:
                        st.markdown("---")
                        st.markdown("##### 개별 컨테이너 선택 복구")
                        st.write("아래 테이블에서 복구할 컨테이너를 선택하세요. ✏️ 칸을 체크하면 복구 전 정보를 수정할 수 있습니다.")

                        _re_msg = st.session_state.pop("recovery_edit_msg", None)
                        if _re_msg:
                            getattr(st, _re_msg[0])(_re_msg[1])

                        recoverable_df.insert(0, '선택', False)
                        recoverable_df.insert(1, 'No.', range(1, len(recoverable_df) + 1))
                        recoverable_df['수정'] = False

                        display_order = ['선택', 'No.'] + [h for h in SHEET_HEADERS if h in recoverable_df.columns and h != 'No.'] + ['수정']

                        # ✏️ 체크 후 팝업을 닫으면 체크가 남아 재오픈되는 것을 막기 위해 키를 회전해 초기화
                        recovery_editor_key = f"recovery_editor_{selected_backup_sheet}_{st.session_state.get('recovery_editor_rev', 0)}"
                        # 행 수만큼 높이를 잡아 스크롤 없이 전부 보이게 한다
                        # (헤더 1행 + 데이터 전체, 한 행당 35px + 테두리 보정 3px)
                        recovery_editor_height = (len(recoverable_df) + 1) * 35 + 3
                        edited_df = st.data_editor(
                            recoverable_df,
                            column_order=display_order,
                            use_container_width=True,
                            hide_index=True,
                            height=recovery_editor_height,
                            key=recovery_editor_key,
                            column_config={
                                "선택": st.column_config.CheckboxColumn(),
                                "No.": {**st.column_config.NumberColumn(disabled=True, width=45), "alignment": "center"},
                                "위치": {**st.column_config.TextColumn("위치", width=45, disabled=True), "alignment": "center"},
                                "컨테이너 번호": st.column_config.TextColumn(disabled=True),
                                "출고처": st.column_config.TextColumn(disabled=True, width=70),
                                "피트수": {**st.column_config.TextColumn(disabled=True), "alignment": "center"},
                                "씰 번호": {**st.column_config.TextColumn(disabled=True), "alignment": "center"},
                                "상태": st.column_config.TextColumn(disabled=True),
                                "등록일시": st.column_config.TextColumn(disabled=True),
                                "완료일시": st.column_config.TextColumn(disabled=True),
                                "수정": st.column_config.CheckboxColumn("✏️", width="small", help="체크하면 해당 컨테이너 수정 팝업이 열립니다."),
                            }
                        )

                        # ✏️ 수정 체크 감지 → 에디터 키를 회전해 표를 초기화한 뒤 수정 팝업을 연다.
                        newly_checked_edit = [
                            row for _, row in edited_df.iterrows()
                            if row.get('수정') and row.get('컨테이너 번호')
                        ]
                        if newly_checked_edit:
                            st.session_state['recovery_editor_rev'] = st.session_state.get('recovery_editor_rev', 0) + 1
                            st.session_state['recovery_pending_edit'] = (newly_checked_edit[0].to_dict(), selected_backup_sheet)
                            st.rerun()

                        # 초기화된 표가 그려진 다음 런에서 팝업을 연다.
                        if st.session_state.get('recovery_pending_edit'):
                            _pe_row, _pe_sheet = st.session_state.pop('recovery_pending_edit')
                            edit_recovery_container_dialog(_pe_row, _pe_sheet)

                        selected_rows = edited_df[edited_df['선택']]

                        if not selected_rows.empty:
                            button_marker("success")
                            if st.button(f"선택된 {len(selected_rows)}개 컨테이너 복구하기", use_container_width=True):
                                rows_to_add = []
                                for index, row in selected_rows.iterrows():
                                    row_to_add = {k: v for k, v in row.to_dict().items() if k in SHEET_HEADERS}
                                    row_to_add['등록일시'] = pd.to_datetime(row_to_add.get('등록일시'), errors='coerce')
                                    row_to_add['완료일시'] = pd.to_datetime(row_to_add.get('완료일시'), errors='coerce')
                                    row_to_add['위치'] = RESTORE_SLOT  # 개별 복구는 등록 페이지 '복원' 전용 슬롯으로 들어간다
                                    # 등록 페이지 슬롯은 '선적중'만 표시하므로 되살릴 때 상태를 선적중으로 되돌린다
                                    row_to_add['상태'] = '선적중'
                                    row_to_add['완료일시'] = ''
                                    rows_to_add.append(row_to_add)

                                # 메인 시트에 일괄 복구
                                success, msg = add_rows_to_gsheet_batch(rows_to_add)
                                if success:
                                    st.session_state.container_list.extend(rows_to_add)
                                    log_change(f"데이터 복구: '{selected_backup_sheet}'에서 {len(rows_to_add)}개 선택 복구 (복원 슬롯)")

                                    # 해당 일별/월별 시트에서만 삭제
                                    # (번호, 등록일시)가 같은 행만 정리 — 같은 번호의 다른 실적은 남긴다
                                    with st.spinner('백업 시트에서 복구된 데이터를 정리하는 중...'):
                                        del_success, del_result = delete_from_backup_sheets(rows_to_add, selected_backup_sheet)
                                    if del_success:
                                        st.success(f"{len(rows_to_add)}개 복구 완료 — 등록 페이지 '복원' 슬롯에 표시됩니다. (백업 시트에서 {del_result}행 정리)")
                                    else:
                                        st.warning(f"복구는 완료됐으나 백업 시트 정리 중 오류 발생: {del_result}")
                                    st.rerun()
                                else:
                                    st.error(f"복구 중 오류 발생: {msg}")

                        st.divider()
                        st.markdown("##### 시트 전체 복구")

                        # 전체 복구는 사용하지 않는다 — 버튼을 누르면 안내 오류만 표시한다.
                        button_marker("neutral")
                        if st.button(f"'{selected_backup_sheet}' 시트의 모든 데이터 추가하기", use_container_width=True):
                            st.error("⛔ 시트 전체 복구는 사용할 수 없습니다. "
                                     "위의 '개별 컨테이너 선택 복구'에서 필요한 컨테이너만 선택해 복구하세요.")

            except Exception as e:
                st.error(f"백업 시트 정보를 불러오는 중 오류가 발생했습니다: {e}")

st.divider()
st.markdown("#### 🗂️ 시트 관리")

# --- 일별 백업 시트 정리 ---
with st.container(border=True):
    st.markdown("##### 🗑️ 오래된 일별 백업 시트 삭제")
    st.info("3개월 이상 된 일별 백업 시트(`백업_YYYY-MM-DD`)를 삭제합니다. 월별 시트는 보존됩니다.")

    # 삭제 대상 미리보기
    spreadsheet_preview = connect_to_gsheet()
    if spreadsheet_preview:
        cutoff = (datetime.now() - timedelta(days=90)).date()
        all_sheet_titles = all_worksheet_titles
        target_daily = [
            s for s in filter_backup_sheets(all_sheet_titles, "daily")
            if datetime.strptime(s.replace(BACKUP_PREFIX, ''), '%Y-%m-%d').date() < cutoff
        ]
        if target_daily:
            st.warning(f"삭제 대상: {len(target_daily)}개 시트 ({', '.join(target_daily)})")
        else:
            st.success("삭제할 오래된 일별 백업 시트가 없습니다.")

    button_marker("danger")
    if st.button("🗑️ 3개월 이상 일별 백업 시트 삭제", use_container_width=True):
        with st.spinner("오래된 일별 백업 시트를 삭제하는 중..."):
            success, result = cleanup_old_daily_sheets(months=3)
        if success:
            if result:
                st.success(f"{len(result)}개 일별 백업 시트가 삭제됐습니다: {', '.join(result)}")
            else:
                st.info("삭제할 오래된 일별 백업 시트가 없습니다.")
        else:
            st.error(f"삭제 중 오류 발생: {result}")

st.markdown("<div style='margin-top:12px;'></div>", unsafe_allow_html=True)

# --- 로그 아카이브 ---
with st.container(border=True):
    st.markdown("##### 📦 로그 아카이브")
    st.info("업데이트 로그가 1000행 초과 시 오래된 로그를 분기별 시트(`로그_YYYY-QN`)로 이관합니다. 최근 200행은 유지됩니다.")

    # 현재 로그 행 수 표시
    spreadsheet_log = connect_to_gsheet()
    if spreadsheet_log:
        try:
            log_values = get_sheet_values_cached("업데이트 로그")
            log_row_count = len(log_values) if log_values else 0
            if log_row_count > 1000:
                st.warning(f"현재 로그: {log_row_count}행 — 아카이브를 권장합니다.")
            else:
                st.success(f"현재 로그: {log_row_count}행 (기준: 1000행)")
        except Exception:
            st.warning("로그 시트 행 수를 불러올 수 없습니다.")

    button_marker("neutral")
    if st.button("📦 로그 아카이브 실행", use_container_width=True):
        with st.spinner("로그를 아카이브하는 중..."):
            success, result = archive_log_sheet(keep_rows=200)
        if success:
            archive_name, archived_count = result
            st.success(f"{archived_count}행을 '{archive_name}' 시트로 이관했습니다. 최근 200행은 유지됩니다.")
        else:
            st.info(result)

st.divider()
st.markdown("#### 📁 백업 데이터 이동")
st.info("백업 시트 간 컨테이너 데이터를 이동합니다. 선적완료를 늦게 눌러 날짜가 잘못 기록된 경우 사용하세요.")

spreadsheet_move = connect_to_gsheet()
if spreadsheet_move:
    all_sheets_move = all_worksheet_titles
    daily_sheets_move = filter_backup_sheets(all_sheets_move, "daily")

    if not daily_sheets_move:
        st.warning("이동할 수 있는 일별 백업 시트가 없습니다.")
    else:
        with st.container(border=True):
            st.markdown("##### 1단계 - 원본 시트 및 컨테이너 선택")

            source_sheet = st.selectbox(
                "원본 시트 선택 (이동할 데이터가 있는 시트)",
                daily_sheets_move,
                key="move_source_sheet"
            )

            # 원본 시트 데이터 로드
            if source_sheet:
                try:
                    source_values = get_sheet_values_cached(source_sheet) or []

                    if len(source_values) < 2:
                        st.warning("선택한 시트에 데이터가 없습니다.")
                    else:
                        source_headers = source_values[0]
                        source_df = pd.DataFrame(source_values[1:], columns=source_headers, dtype=str)
                        source_df.replace('', pd.NA, inplace=True)

                        # 컨테이너 선택 (멀티셀렉트) — 같은 번호가 여러 건이면('기타' 예외)
                        # 출고처·등록일시를 붙여 항목마다 구분되게 한다.
                        source_records = [r for r in source_df.to_dict('records')
                                          if pd.notna(r.get('컨테이너 번호'))]
                        _move_nos = [r['컨테이너 번호'] for r in source_records]
                        move_labels = [
                            f"{r['컨테이너 번호']} ({r.get('출고처') if pd.notna(r.get('출고처')) else '-'}, "
                            f"등록 {registered_at_key(r.get('등록일시')) or '-'})"
                            if _move_nos.count(r['컨테이너 번호']) > 1 else r['컨테이너 번호']
                            for r in source_records
                        ]
                        label_to_record = dict(zip(move_labels, source_records))
                        selected_labels = st.multiselect(
                            "이동할 컨테이너 선택",
                            list(label_to_record.keys()),
                            key="move_containers"
                        )
                        selected_records = [label_to_record[l] for l in selected_labels if l in label_to_record]
                        selected_containers = selected_records

                        if selected_containers:
                            # 선택된 컨테이너 미리보기 (선택한 그 행들만)
                            preview_df = pd.DataFrame(selected_records)
                            display_cols = [c for c in ['컨테이너 번호', '출고처', '피트수', '상태', '등록일시', '완료일시'] if c in preview_df.columns]
                            st.dataframe(preview_df[display_cols], use_container_width=True, hide_index=True)

                            st.markdown("##### 2단계 - 대상 날짜 및 옵션 설정")
                            col1, col2 = st.columns(2)

                            with col1:
                                # 원본 시트 날짜에서 하루 전을 기본값으로
                                source_date = datetime.strptime(
                                    source_sheet.replace(BACKUP_PREFIX, ''), '%Y-%m-%d'
                                ).date()
                                default_target = source_date - timedelta(days=1)
                                target_date = st.date_input(
                                    "대상 날짜 선택",
                                    value=default_target,
                                    key="move_target_date"
                                )

                            with col2:
                                update_done_time = st.checkbox(
                                    "완료일시도 대상 날짜로 수정",
                                    value=True,
                                    key="move_update_done_time",
                                    help="체크 시 완료일시가 선택한 대상 날짜 00:00:00으로 변경됩니다."
                                )

                            target_date_str = target_date.strftime('%Y-%m-%d')
                            target_daily_name = f"{BACKUP_PREFIX}{target_date_str}"

                            st.markdown(f"**이동 요약:** `{source_sheet}` → `{target_daily_name}` / {len(selected_containers)}개 컨테이너" +
                                        (" / 완료일시 수정" if update_done_time else ""))

                            button_marker("primary")
                            if st.button("📁 선택한 컨테이너 이동", use_container_width=True):
                                with st.spinner("데이터를 이동하는 중..."):
                                    success, result = move_containers_between_backup_sheets(
                                        items=selected_records,
                                        source_sheet_name=source_sheet,
                                        target_date_str=target_date_str,
                                        update_completion_date=update_done_time
                                    )
                                if success:
                                    st.success(f"{result}개 컨테이너를 '{target_daily_name}'으로 이동했습니다!")
                                    st.rerun()
                                else:
                                    st.error(f"이동 중 오류 발생: {result}")

                except Exception as e:
                    st.error(f"원본 시트 데이터를 불러오는 중 오류가 발생했습니다: {e}")
