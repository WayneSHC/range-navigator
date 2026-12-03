# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
TrendPoint - 均線觸價通知的純函式元件 (spec 014)。

本模組提供的**無狀態純函式**：

1. `compute_ma_set`：由日線收盤價計算週／月／季／半年／年線（簡單移動平均）；
   `compute_ema_set`：EMA（2026-12 擴充，**只供現況區塊顯示，不是觸發線**）。
2. `detect_cross_below`：判定比較價是否**向下穿越**某條均線；
   `find_cross_below_bars` 以同一判定式掃描整段收盤價（監控端用它）。
3. `format_ma_snapshot`：產生附在每則推播尾端的「均線現況」文字區塊。

刻意與 `ladder_system.py` 分離的理由：那是「交易訊號的指標組裝入口」，
其對外契約（spec 004 的前綴一致性、無狀態）是為回測服務；本模組的均線是
**通知用的參考價位**，不進入任何訊號或回測路徑。混入會擴大該入口的職責，
並讓「這條均線有沒有進訊號」變得不明確——而答案必須是明確的「沒有」。

本模組不 import `monitor_signals` / `backtester` / `ladder_system`（單向依賴），
不讀 config、不做 I/O，故可獨立單元測試。
"""

from typing import Dict, Hashable, List, Optional, Sequence

import pandas as pd


def compute_ma_set(daily_close: pd.Series,
                   periods: Dict[str, int]) -> Dict[str, Optional[float]]:
    """
    由**已收盤**日線收盤價計算各週期的簡單移動平均 (SMA)。

    參數:
        daily_close: 已收盤日線收盤價序列（時序遞增）。呼叫端負責排除
            當日進行中的 K 線——本函式不知道「今天」是哪天。
        periods: {線別: 週期根數}，例如 {"yearly": 240}。

    回傳:
        {線別: 均線值 或 None}。鍵集合與 `periods` 相同。

    **資料不足一律回傳 None，不回傳 NaN、不回傳 0、不以較短窗口替代。**

    為何禁止 `min_periods=1`：`ladder_system.calculate_regime_filter`
    （`ladder_system.py:463`）刻意使用 `rolling(..., min_periods=1)`，
    那是為了避免 200 日暖機期把**整段回測**封死——寧可放行也不要沒有結果。
    用在**通知**上後果完全相反：一檔上市 30 天的股票會被算出一條「年線」
    並推播給使用者，那是誤報，而誤報比漏報更糟。

    為何回傳 None 而非 NaN：`NaN > x` 恰好為 False，看似「剛好正確」，
    但那是實作巧合而非契約——一旦中間插入 `fillna()` 或改用 numpy 比較
    就會翻轉（同 `ladder_system.py:645-649` 的 `atr_ready` 教訓）。
    `None` 迫使呼叫端顯式處理。

    本函式不就地修改輸入。
    """
    result: Dict[str, Optional[float]] = {}
    n = len(daily_close)

    for name, period in periods.items():
        if n < period:
            result[name] = None
            continue
        # 明確取最後 period 根求平均——不使用 rolling，避免任何 min_periods 的餘地
        result[name] = float(daily_close.iloc[-period:].mean())

    return result


# EMA 資料充足門檻＝span 的倍數。起點權重在 k 根後約剩 exp(-2k/(N+1))：
# k=N 時仍約 13%（數值明顯取決於序列從哪天開始），k=3N 時約 0.25%。
EMA_WARMUP_MULTIPLIER = 3


def compute_ema_set(daily_close: pd.Series,
                    spans: Sequence[int]) -> Dict[int, Optional[float]]:
    """
    由**已收盤**日線收盤價計算各 span 的指數移動平均 (EMA)，2026-12 擴充。

    **只供「均線現況」區塊顯示，不是觸發線**——回傳值刻意以 span（int）為鍵、
    與 `compute_ma_set` 的線別字串分開，使它無法被誤傳進 `detect_cross_below`。

    公式與儀表板 K 線圖相同（`ladder_system.calculate_ema`：
    `ewm(span, adjust=False)`），由 `tests/test_ma_lines.py` 綁住；本模組不
    import `ladder_system`（單向依賴，見模組 docstring），故此處另寫一份。

    資料不足（< `EMA_WARMUP_MULTIPLIER` × span 根）回傳 None，理由同
    `compute_ma_set`：誤報比漏報更糟。門檻比 SMA 長，是因為 EMA 的值取決於
    序列起點，根數剛好等於 span 時仍不可信。
    """
    n = len(daily_close)
    result: Dict[int, Optional[float]] = {}

    for span in spans:
        if n < EMA_WARMUP_MULTIPLIER * span:
            result[span] = None
            continue
        result[span] = float(daily_close.ewm(span=span, adjust=False).mean().iloc[-1])

    return result


def detect_cross_below(prev_price: float,
                       curr_price: float,
                       ma_set: Dict[str, Optional[float]]) -> List[str]:
    """
    判定比較價是否**向下穿越**各條均線，回傳觸發的線別清單。

    判定式（對每條 `ma` 不為 None 的線）::

        穿越成立 ⟺ prev_price > ma  AND  curr_price <= ma

    `<=` 對應原始需求的「達到或低於」——**觸及**均線即算，不必跌破。

    為何是事件（穿越）而非狀態（低於）：去重鍵含 `bar_time`
    （`monitor_signals.py:44-50`），狀態式判定會在價格持續低於均線的期間
    **每根發一次**。使用者已於 2026-07-30 確認採事件語意；其盲點
    （開啟功能時已在均線下方的標的永不觸發）由儀表板現況表補上
    （spec 014 US4／FR-013），而非退回狀態播報。

    **僅偵測向下穿越**。向上突破（站回均線）是對稱但獨立的需求，
    未要求即不做（避免推播量倍增）；需要時可沿用同一機制擴充。

    `ma` 為 None 的線一律略過，不參與判定、不拋錯。
    """
    triggered: List[str] = []

    for name, ma in ma_set.items():
        if ma is None:
            continue
        if prev_price > ma and curr_price <= ma:
            triggered.append(name)

    return triggered


def find_cross_below_bars(closes: pd.Series,
                          ma_set: Dict[str, Optional[float]]) -> Dict[str, Hashable]:
    """
    掃描整段收盤價，回傳每條**曾被向下穿越**的線 → 最近一次穿越那根的索引標籤。

    逐對套用 `detect_cross_below`（判定式與單對比較完全相同），只是不再只看
    最後一對。為何需要（2026-12 修正）：雲端排程每 30 分鐘一輪，若只比最後
    兩根已收盤 K，等於只看每輪的最後 5 分鐘；其餘時段的跌破到下一輪時前值
    已在下方，條件永不成立而漏推。

    參數:
        closes: 收盤價序列（時序遞增）。**呼叫端決定窗口**——監控端傳入
            「前一交易日最後一根＋當日全部已收盤棒」：多帶的那一根是開盤跳空
            跌破的前值（同 research D2 的理由），且均線在同一交易日內為常數，
            故窗口不得跨到更早的交易日（那幾天的均線值不同）。
        ma_set: 同 `detect_cross_below`；值為 None 之線略過。

    回傳:
        {線別: 穿越棒的索引標籤}。同一線多次穿越時取**最近一次**——
        最接近推播當下，也最可能與收件者此刻看到的價位一致。首根沒有前值，
        不構成穿越；空序列或單根序列回傳空 dict。

    事件語意不變：跌破後又站回，事件仍成立（是否通知由呼叫端的每日去重決定）。
    """
    found: Dict[str, Hashable] = {}
    values = closes.tolist()
    labels = closes.index

    for i in range(1, len(values)):
        for name in detect_cross_below(values[i - 1], values[i], ma_set):
            found[name] = labels[i]     # 後者覆寫前者 → 保留最近一次

    return found


def deviation_pct(price: float, ma: Optional[float]) -> Optional[float]:
    """
    乖離幅度 `(price - ma) / ma`，供通知訊息與儀表板現況表共用（FR-009／FR-013）。

    `ma` 為 None 或 0 時回傳 None——呼叫端須顯式處理（不得顯示 0 或空白，
    那會與「價格恰在均線上」混淆）。
    """
    if ma is None or ma == 0:
        return None
    return (price - ma) / ma


def ordered_line_names(periods: Dict[str, int]) -> List[str]:
    """
    依週期由短到長排序線別——使通知與儀表板的呈現順序穩定
    （月→季→半年→年），不受 dict 插入順序影響。
    """
    return sorted(periods, key=lambda name: periods[name])


# 線別 → 中文顯示名稱。通知訊息與儀表板共用，避免兩處各自維護而漂移。
LINE_LABELS: Dict[str, str] = {
    "weekly": "週線",
    "monthly": "月線",
    "quarterly": "季線",
    "half_yearly": "半年線",
    "yearly": "年線",
}


def line_label(name: str) -> str:
    """回傳線別的中文顯示名稱；未知線別回傳原名（不拋錯）。"""
    return LINE_LABELS.get(name, name)


def alert_type_for(name: str) -> str:
    """
    線別 → 去重用的 `alert_type`（見 spec 014 data-model.md §3）。

    與既有六種告警（BULLISH_MSS 等）無命名衝突。
    """
    return f"MA_CROSS_BELOW_{name.upper()}"


# 「均線現況」區塊的標題行。推播訊息與測試共用單一來源——測試以此辨識區塊，
# 兩處各寫一份字面值會在改文案時讓測試悄悄失去鑑別力。
SNAPSHOT_HEADER = "── 均線現況 ──"

# 說明行。刻意**不含**「乖離:」字樣：既有的跌破通知以該欄位標示「觸發的是哪條
# 線」，若現況區塊也出現同樣字樣，兩者在訊息裡就分不出主從。
SNAPSHOT_NOTE = "（日線 SMA，截至前一交易日；括號為現價乖離）"
# 區塊含 EMA 時改用此行；未設定 EMA 時沿用上一行，區塊逐字與擴充前相同。
SNAPSHOT_NOTE_WITH_EMA = "（日線 SMA／EMA，截至前一交易日；括號為現價乖離）"


def ema_label(span: int) -> str:
    """EMA 的顯示名稱。刻意不用「月線」等俗名——那專指 SMA，混用會讓兩者分不清。"""
    return f"EMA{span}"

# 資料不足之線的顯示文字。**不得**顯示空白或 0——後者會與「價格恰在均線上」
# 混淆（同 FR-013 對儀表板現況表的要求）。
INSUFFICIENT_LABEL = "資料不足"


def format_ma_snapshot(ma_set: Dict[str, Optional[float]],
                       periods: Dict[str, int],
                       price: float,
                       ema_set: Optional[Dict[int, Optional[float]]] = None) -> str:
    """
    產生可直接附在推播訊息尾端的「均線現況」文字區塊。

    這是**狀態播報**，與 `detect_cross_below` 的**事件**語意刻意並存：
    穿越通知回答「剛剛發生什麼」，本區塊回答「現在各條線在哪」。使用者要在
    收到任何一則推播時就看得到全部均線位置，不必回頭查儀表板。

    參數:
        ma_set: `compute_ma_set` 的輸出（線別 → 均線值或 None）。
        periods: {線別: 週期根數}；**呈現順序由此決定**（短→長）。
        price: 比較價（5 分線已收盤棒的收盤價），用於計算乖離。
        ema_set: `compute_ema_set` 的輸出（span → EMA 值或 None），列在 SMA
            各線之後、依 span 由短到長。None 或空 dict 時區塊逐字與擴充前相同。

    回傳:
        以兩個換行起首的區塊字串，可直接串接於訊息之後；
        `periods` 與 `ema_set` 皆為空（總開關關閉或全線關閉）時回傳**空字串**——
        呼叫端無條件串接即可，不需自行判斷。

    資料不足之線顯示「資料不足」而非略過：漏掉一行會讓使用者以為那條線
    不存在，而真相是「算不出來」——兩者在決策上完全不同。

    本函式不做 I/O、不讀 config，格式化以外不含任何判定邏輯。
    """
    ema_set = ema_set or {}
    if not periods and not ema_set:
        return ""

    def _row(label: str, value: Optional[float]) -> str:
        if value is None:
            return f"{label}: {INSUFFICIENT_LABEL}"
        dev = deviation_pct(price, value)
        dev_text = "" if dev is None else f"（{dev:+.2%}）"
        return f"{label}: {value:.2f}{dev_text}"

    lines = [SNAPSHOT_HEADER, SNAPSHOT_NOTE_WITH_EMA if ema_set else SNAPSHOT_NOTE]
    for name in ordered_line_names(periods):
        lines.append(_row(f"{line_label(name)} ({periods[name]} 日)", ma_set.get(name)))
    for span in sorted(ema_set):
        lines.append(_row(ema_label(span), ema_set[span]))

    return "\n\n" + "\n".join(lines)


def build_status_rows(daily_close: pd.Series,
                      periods: Dict[str, int],
                      current_price: float) -> List[dict]:
    """
    產生「均線現況」表的列（spec 014 US4／FR-013），供儀表板呈現。

    每列含：線別（中文）、均線值、目前價、位置、乖離。
    **資料不足之線的 `ma` / `position` / `deviation` 一律為 None**——
    呈現端須顯示「資料不足」，不得顯示空白或 0（FR-013）。

    本函式只計算不呈現、只讀不發——不觸發任何推播（FR-014）。
    """
    ma_set = compute_ma_set(daily_close, periods)
    rows: List[dict] = []

    for name in ordered_line_names(periods):
        ma = ma_set[name]
        rows.append({
            "line": name,
            "label": line_label(name),
            "period": periods[name],
            "ma": ma,
            "price": current_price,
            "position": None if ma is None else ("在上" if current_price > ma else "在下"),
            "deviation": deviation_pct(current_price, ma),
        })

    return rows
