# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
TrendPoint - 實時訊號監控與去重推播程式 (Signal Monitor)

本程式支援：
1. 讀取與計算最新 K 線指標（階梯軌跡、MSS/BOS 突破、三關價邊界）。
2. 在本地 SQLite 資料庫中維持去重記錄表 `sent_alerts`。
3. 提供測試推播參數 `--test-alert` 與單次查詢參數 `--once`。
4. 提供自動化定時循環輪詢。
"""

import os
import sqlite3
import argparse
import sys
import time
import datetime
import pandas as pd
from typing import Optional

from alerts import AlertManager
from data_ingestion import fetch_stock_data, clean_kline_dataframe
from data_sources import get_adapter
from instruments import AssetClass, InstrumentRegistry
import ladder_system
import alert_outcomes
from config import load_config

# 載入設定檔以確保與全域一致
cfg = load_config()
DB_PATH = cfg.data.database_path
# spec 003：迭代全部 instrument（現貨 tickers + 結構化期貨），推播能力多空齊備
REGISTRY = InstrumentRegistry.from_config(cfg.data.tickers, cfg.data.instruments)

# ---------------------------------------------------------------------------
# spec 015：推播訊號的事後表現追蹤（觀察層）
# ---------------------------------------------------------------------------

#: 監控端結構參數的**單一來源**（spec 015 FR-005）。
#:
#: 這組值同時餵給 `build_indicator_frame` 與參數識別值——維持兩份會讓「紀錄
#: 宣稱的參數」與「實際使用的參數」悄悄分歧，而那正是參數識別值存在的理由。
#: `swing_n` / `volume_mult` 原先未顯式傳入（沿用 `build_indicator_frame` 的
#: 預設），此處明列：留作隱含值會讓 ladder_system 改預設時，識別值默默說謊。
#: **值本身與 spec 015 實作前逐字相同**，行為零變更由 SC-001 的基準比對證明。
MONITOR_STRUCTURE_PARAMS = {
    "structure_period": 10,
    "use_fvg": True,
    "fvg_lookback": 3,
    "swing_n": 2,
    "volume_mult": 1.5,
}


class _NullRecorder:
    """總開關關閉時的空物件——不建立目錄、不讀檔、不寫檔（FR-019／SC-001）。"""
    enabled = False

    def record(self, *args, **kwargs):
        pass

    def mark_notified(self, *args, **kwargs):
        pass

    def flush(self):
        return 0


class _OutcomeRecorder:
    """
    本輪偵測的紀錄收集器（spec 015）。

    **記錄時機為「偵測當下」，不是「推播成功後」**（FR-001）：沿用
    `mark_alert_as_sent` 的時機會讓樣本被通知管道故障汙染——LINE 掛掉那一輪
    就等於訊號沒發生過。`notified` 另以 `mark_notified()` 補記。

    **故障隔離**（FR-010）：所有方法內部吞掉例外並印一行提示。觀察層的問題
    絕不能阻斷推播——比照 `init_sent_alerts_db` 的既有風格。
    """
    enabled = True

    def __init__(self, log_dir: str, fingerprint: str):
        self._log_dir = log_dir
        self._fingerprint = fingerprint
        self._pending = {}

    def record(self, ticker, bar_time, alert_type, timeframe, bar):
        try:
            rec = alert_outcomes.make_record(
                ticker=ticker, bar_time=bar_time, alert_type=alert_type,
                timeframe=timeframe, bar=bar,
                param_fingerprint=self._fingerprint,
            )
            key = alert_outcomes.record_key(rec)
            if key in self._pending:
                # 同一輪重複偵測 → 保留首筆（含其 notified 狀態）
                self._pending[key] = alert_outcomes.merge_record(self._pending[key], rec)
            else:
                self._pending[key] = rec
        except Exception as e:
            print(f"提示：{ticker} 事後表現紀錄收集失敗（{e}），不影響推播。")

    def mark_notified(self, ticker, bar_time, alert_type):
        try:
            key = alert_outcomes.make_key(ticker, bar_time, alert_type)
            if key in self._pending:
                self._pending[key]["notified"] = True
        except Exception as e:
            print(f"提示：{ticker} 事後表現紀錄標記失敗（{e}），不影響推播。")

    def flush(self):
        """函式尾端一次寫回（單次檔案 I/O，非每分支各寫一次）。"""
        if not self._pending:
            return 0
        try:
            return alert_outcomes.upsert_records(
                self._log_dir, list(self._pending.values()))
        except Exception as e:
            print(f"提示：事後表現紀錄寫入失敗（{e}），不影響推播。")
            return 0
        finally:
            self._pending = {}


def make_outcome_recorder(ticker: str):
    """
    依組態建立紀錄器；總開關關閉時回傳空物件（完全不進入本案任何路徑）。
    """
    try:
        conf = cfg.alerts.outcome_tracking
        if not conf.enabled:
            return _NullRecorder()
        _p = cfg.strategy.get_params_for_ticker(ticker)
        fingerprint = alert_outcomes.build_fingerprint(
            **MONITOR_STRUCTURE_PARAMS,
            use_bos_volume=_p.use_bos_volume,
            bos_volume_mult=_p.bos_volume_mult,
            bos_volume_period=_p.bos_volume_period,
        )
        return _OutcomeRecorder(conf.log_dir, fingerprint)
    except Exception as e:
        print(f"提示：事後表現紀錄器建立失敗（{e}），本輪不記錄，不影響推播。")
        return _NullRecorder()


def run_outcome_backfill() -> int:
    """
    回填既有紀錄的前瞻結果（FR-011／FR-012）。

    讀取既有日線表（走 `safe_load_db_data`），**不發出任何對外資料請求**——
    行情資料可重抓，故回填可在任何時間執行、任意次數重跑，不需新排程。
    """
    try:
        conf = cfg.alerts.outcome_tracking
        if not conf.enabled:
            return 0
    except Exception:
        return 0

    def _daily_loader(ticker, timeframe):
        from db_security import safe_load_db_data, table_name_for
        from instruments import equity_instrument
        inst = REGISTRY.get(ticker) if hasattr(REGISTRY, "get") else None
        if inst is None:
            inst = next((i for i in REGISTRY.all() if i.id == ticker), None)
        if inst is None:
            inst = equity_instrument(ticker)
        return safe_load_db_data(DB_PATH, table_name_for(inst, "daily"))

    try:
        changed = alert_outcomes.backfill(conf.log_dir, conf.horizons, _daily_loader)
        if changed:
            print(f"事後表現：回填 {changed} 列。")
        return changed
    except Exception as e:
        print(f"提示：事後表現回填失敗（{e}），不影響推播。")
        return 0


def init_sent_alerts_db(db_path: str):
    """
    初始化訊號發送去重資料表。
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_alerts (
            ticker TEXT,
            bar_time TEXT,
            alert_type TEXT,
            sent_time TEXT,
            PRIMARY KEY (ticker, bar_time, alert_type)
        )
        """)
        conn.commit()
    except Exception as e:
        print(f"錯誤：初始化去重資料表失敗: {e}")
    finally:
        conn.close()

def is_alert_already_sent(ticker: str, bar_time: str, alert_type: str) -> bool:
    """
    查詢該 K 線時間之特定訊號是否已發送過。
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM sent_alerts WHERE ticker=? AND bar_time=? AND alert_type=?",
            (ticker, str(bar_time), alert_type)
        )
        result = cursor.fetchone()
        return result is not None
    except Exception as e:
        print(f"錯誤：查詢去重紀錄失敗: {e}")
        return False
    finally:
        conn.close()

def mark_alert_as_sent(ticker: str, bar_time: str, alert_type: str):
    """
    將已成功發送的警示訊息時間戳記與型態寫入資料庫。
    """
    conn = sqlite3.connect(DB_PATH)
    sent_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO sent_alerts (ticker, bar_time, alert_type, sent_time) VALUES (?, ?, ?, ?)",
            (ticker, str(bar_time), alert_type, sent_time)
        )
        conn.commit()
    except Exception as e:
        print(f"錯誤：寫入去重紀錄失敗: {e}")
    finally:
        conn.close()

def select_closed_bar_indices(bar_times: pd.DatetimeIndex,
                              now: pd.Timestamp,
                              bar_interval: pd.Timedelta) -> tuple:
    """
    回傳 (latest_idx, prev_idx)，latest 為「最新已收盤」K 線的位置索引。

    盤中執行時，yfinance 回傳的最後一根 K 線是進行中的 bar——其
    close/high/low/volume 都會持續變動，以它判定訊號會產生「推播後
    訊號又消失」的 repaint。若 now 尚未到達末根時間 + K 線間隔，
    表示末根尚未收盤，一律改用倒數第二根作為最新已收盤 K 線。
    """
    if now < bar_times[-1] + bar_interval:
        return -2, -3
    return -1, -2


def session_window(df: pd.DataFrame, latest_idx: int) -> pd.DataFrame:
    """
    均線穿越的掃描窗口：最新已收盤棒**所屬交易日**的全部已收盤棒，外加其前一根。

    為何不是只取 latest/prev 兩根（2026-12 修正）：雲端排程每 30 分鐘一輪，
    兩根比較只涵蓋每輪最後 5 分鐘，其餘時段的跌破永遠漏推。

    窗口邊界的理由：
      - 多帶的前一根（通常是前一交易日最後一根）是開盤跳空跌破的前值——
        沿用 spec 014 research D2「跳空跌破必須抓到」的要求。
      - 不跨到更早的交易日：均線由「截至前一交易日」的日線算出，同一交易日內
        為常數，但換日就變了；拿今天的均線去判昨天的棒是錯的。
      - 只到 `latest_idx` 為止：其後若有進行中的棒，不得參與判定（repaint 防禦，
        同 `select_closed_bar_indices`）。

    `latest_idx` 可為負數位置索引（`select_closed_bar_indices` 的回傳值）。
    """
    pos = latest_idx % len(df)
    closed = df.iloc[:pos + 1]
    day = closed.index[-1].normalize()
    in_day = closed.index.normalize() == day
    first = int(in_day.argmax())        # 索引遞增 → 當日棒連續位於尾端
    return closed.iloc[max(first - 1, 0):]


def instrument_label(ticker: str, instrument=None) -> str:
    """推播訊息裡的標的顯示名。

    台指類三商品（TXF/MTX/TMF）追蹤同一個指數，訊號序列幾乎相同——只印代碼
    會讓同一個訊號的三則通知看起來像重複發送。故期貨顯示「商品名（代碼）」，
    讓收件者一眼看出這是大台、小台還是微台。

    現貨走 `equity_instrument`，其 `display_name` 恆等於 id，因此本函式回傳
    的字串與引入它之前**逐字相同**——既有現貨告警文案零變更。
    """
    if instrument is None:
        return ticker
    name = getattr(instrument, "name", "") or ticker
    return ticker if name == ticker else f"{name}（{ticker}）"


def check_new_signals(ticker: str, alert_mgr: AlertManager, instrument=None):
    """
    獲取最新數據，計算指標並發送滿足條件的警訊。

    spec 003：instrument 為 futures 時走 adapter 取數（daily 時框），訊號多空文案
    既有齊備；source == "mock" 時訊息加【MOCK 資料—dry-run】前綴——能力完備、
    待真源生效（真實期貨資料源接上即自動去前綴）。
    """
    is_futures = (
        instrument is not None
        and getattr(instrument.asset_class, "value", instrument.asset_class) == "futures"
    )
    # 訊息用顯示名（期貨帶商品別）。去重鍵與事後追蹤紀錄仍用 `ticker`——
    # 那些是識別碼，不隨文案變動。
    inst_label = instrument_label(ticker, instrument)
    mock_prefix = ""
    if is_futures:
        tf = "daily" if "daily" in instrument.timeframes else instrument.timeframes[0]
        print(f"\n正在載入期貨 {ticker}（{instrument.source}/{tf}）數據進行訊號分析...")
        if instrument.source == "taifex":
            # spec 010（analyze H1）：真源監控取數 = DB 連續表（歷史）+ 當日端點
            # （至多 1 請求/輪詢）；**不得**呼叫重量 fetch()（會觸發全歷史回填）。
            from db_security import safe_load_db_data, table_name_for
            try:
                df = safe_load_db_data(DB_PATH, table_name_for(instrument, tf))
            except Exception:
                df = None
            if df is None or df.empty:
                print(f"警告：{ticker} 連續表尚未回填（請先執行 run_ingestion），略過此標的。")
                return
            today = pd.Timestamp.now().normalize()
            if df.index.max() < today:
                try:
                    latest_raw = get_adapter("taifex").fetch_latest(instrument)
                except Exception as e:
                    latest_raw = None
                    print(f"提示：{ticker} 當日端點暫不可用（{e}），以既有入庫資料判定。")
                if latest_raw is not None and not latest_raw.empty:
                    # 當日近月近似：取當日量最大之月契約列（僅供訊號提示、不入庫；
                    # 正式連續序列仍由 ingestion 之 rollover 引擎產生）
                    top = latest_raw.sort_values("volume").iloc[-1]
                    bar_date = pd.Timestamp(top["date"])
                    # 補值前提是「這根比庫內末根**新**」，而非上方「今天比末根晚」：
                    # 非交易日（週末/假日）時鐘前進、端點回的仍是前一交易日那根，
                    # 以時鐘為準會把同一根 append 第二次——階梯系統的 rolling 結構
                    # 會把同一根算兩次，等同窗口位移一格而翻轉訊號判定。
                    # 落後的日期同樣不補（會插入亂序列，rolling 一併失真）。
                    if bar_date > df.index.max():
                        df = pd.concat([df, pd.DataFrame([{
                            "open": top["open"], "high": top["high"],
                            "low": top["low"], "close": top["close"],
                            "volume": top["volume"],
                        }], index=[bar_date])])
        else:
            df = get_adapter(instrument.source).fetch(instrument, tf)
        bar_interval = pd.Timedelta(days=1) if tf == "daily" else pd.Timedelta(minutes=5)
        if instrument.source == "mock":
            mock_prefix = "【MOCK 資料—dry-run】"
    else:
        # 下載最新 5 天的 5 分鐘線，以獲取最新即時資料
        print(f"\n正在下載 {ticker} 最新即時數據進行訊號分析...")
        df = fetch_stock_data(ticker=ticker, period="5d", interval="5m")
        bar_interval = pd.Timedelta(minutes=5)

    if df is None or df.empty:
        print(f"警告：未能獲取 {ticker} 數據，略過此標的。")
        return

    # 盤中提示註記：低於日線的時框（現行＝現貨 5 分線）**未經回測驗證**——
    # 回測/消融/UI 入口一律走日線，且本函式的結構參數為硬編碼常數、與 config
    # 的策略參數不同源。此為刻意設計（盤中即時提示），非缺陷；定位與理由見
    # CLAUDE.md 監控段與 docs/reviews/2026-07-30-tradingview-mcp-workflow-review.md。
    # 註記不影響去重（鍵為 ticker/bar_time/alert_type，與訊息內容無關）。
    intraday_note = ""
    if bar_interval < pd.Timedelta(days=1):
        intraday_note = ("\n\n※ 盤中提示，非回測驗證訊號"
                         "（監控走盤中時框與硬編碼結構參數；回測走日線與 config 參數）。")

    # 2. 計算技術指標與多空訊號
    # 正典組裝入口：與回測引擎共用 ladder_system.build_indicator_frame，
    # 消除兩端重複內聯。監控端不需市況濾網，故 include_regime=False。
    # 即時告警亦套 FVG 確認（spec 002 R6，減少假反轉告警）；monitor 現不穿線
    # strategy 參數，故用常數預設 use_fvg=True, fvg_lookback=3。
    # spec 012：本案三個新參數自 config 穿線（預設關閉 → 行為與實作前逐字相同）。
    # **既有的 structure_period=10 / use_fvg=True / fvg_lookback=3 硬編碼保持不動**——
    # 順手把它們也改成走 config 會改變預設行為（config 的 structure_period 與
    # use_fvg 值不同），那是另一案的事（research.md D5）。
    # spec 015：結構參數改由 MONITOR_STRUCTURE_PARAMS 提供（**值逐字相同**），
    # 使參數識別值與實際使用的參數共用單一來源；行為零變更由 SC-001 證明。
    _p = cfg.strategy.get_params_for_ticker(ticker)
    df = ladder_system.build_indicator_frame(
        df, include_regime=False,
        **MONITOR_STRUCTURE_PARAMS,
        use_bos_volume=_p.use_bos_volume,
        bos_volume_mult=_p.bos_volume_mult,
        bos_volume_period=_p.bos_volume_period)

    # 3. 取得最新「已收盤」的 K 線與其前一根進行突破判斷。
    # 盤中末根是進行中的 bar，不得用於訊號判定（repaint 防禦）
    if len(df) < 3:
        return

    # bar_interval 已依資料時框設定（現貨 5m / 期貨依 instrument 時框）
    now = pd.Timestamp.now(tz=df.index.tz)
    latest_idx, prev_idx = select_closed_bar_indices(df.index, now, bar_interval)

    latest_time = df.index[latest_idx]
    latest_bar = df.iloc[latest_idx]
    prev_bar = df.iloc[prev_idx]

    # spec 015：本輪的事後表現紀錄收集器。總開關關閉時為空物件，
    # 下方所有 recorder.* 呼叫皆為 no-op（不建立目錄、不讀寫檔）。
    recorder = make_outcome_recorder(ticker)
    tf_label = "daily" if bar_interval >= pd.Timedelta(days=1) else "5m"

    # 3.5 均線脈絡（spec 014 擴充）：日線表**只讀一次**，同時供
    #     (a) 附加在每則推播尾端的「均線現況」區塊
    #     (b) 下方訊號 D 的向下穿越判定
    # 分兩次讀會讓同一則訊息裡的「觸發線均線值」與「現況區塊的同一條線」
    # 可能取自不同快照而互相矛盾。總開關關閉／期貨標的時回傳 None。
    ma_ctx = build_ma_context(ticker, instrument,
                              latest_time=latest_time, is_futures=is_futures,
                              price=float(latest_bar['close']))
    ma_note = ma_ctx["snapshot"] if ma_ctx else ""

    # 4. 判定與推播訊號
    # 訊號 A：MSS 結構破壞 (1為多頭突破，-1為空頭突破)
    # 訊號決策採用上一根已關閉 K 線的訊號，防範看前偏誤與訊號飄移
    if latest_bar['mss_signal'] == 1:
        alert_type = "BULLISH_MSS"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【多頭反轉訊號】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 偵測到最新 K 線看漲 MSS 結構破壞，大成交量突破前高，趨勢可能反轉向上！\n當前階梯參考價: {latest_bar['ladder']:.2f}"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)
                
    elif latest_bar['mss_signal'] == -1:
        alert_type = "BEARISH_MSS"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【空頭反轉訊號】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 偵測到最新 K 線看跌 MSS 結構破壞，大成交量跌破前低，趨勢可能反向做空！\n當前階梯參考價: {latest_bar['ladder']:.2f}"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)

    # 訊號 B：BOS 趨勢延續 (1為多頭強勢突破，-1為空頭強勢突破)
    # spec 012：濾網啟用時，BOS 告警額外要求量能確認——使監控端與回測端對
    # 「續勢進場候選」的判定一致（量能未達門檻的 BOS 不推播）。MSS 告警不受影響。
    bos_volume_ok = (not _p.use_bos_volume) or bool(latest_bar.get('bos_volume_ok', True))
    if latest_bar['bos_signal'] == 1 and bos_volume_ok:
        alert_type = "BULLISH_BOS"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【多頭趨勢延續】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 偵測到 BOS 結構連續突破，多頭力道持續加強！\n當前階梯參考價: {latest_bar['ladder']:.2f}"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)
                
    elif latest_bar['bos_signal'] == -1 and bos_volume_ok:
        alert_type = "BEARISH_BOS"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【空頭趨勢延續】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 偵測到 BOS 結構連續跌破，空頭趨勢強烈加壓！\n當前階梯參考價: {latest_bar['ladder']:.2f}"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)

    # 訊號 C：三關價邊界突破
    # 最新 K 線收盤價突破上關價
    if latest_bar['close'] > latest_bar['upper_price'] and prev_bar['close'] <= prev_bar['upper_price']:
        alert_type = "BREAK_UPPER_BAND"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【突破上關價】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 價格收盤強勢站上昨日三關價之上關位 ({latest_bar['upper_price']:.2f})！多頭波段進入強勢區域。"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)
                
    # 最新 K 線收盤價跌破下關價
    elif latest_bar['close'] < latest_bar['lower_price'] and prev_bar['close'] >= prev_bar['lower_price']:
        alert_type = "BREAK_LOWER_BAND"
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）
        recorder.record(ticker, latest_time, alert_type, tf_label, latest_bar)
        if not is_alert_already_sent(ticker, latest_time, alert_type):
            msg = f"<b>【跌破下關價】</b>\n標的: {inst_label}\n時間: {latest_time}\n價格: {latest_bar['close']:.2f}\n說明: 價格收盤跌破昨日三關價之下關位 ({latest_bar['lower_price']:.2f})！空頭波段進入弱勢區域。"
            if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
                mark_alert_as_sent(ticker, latest_time, alert_type)
                recorder.mark_notified(ticker, latest_time, alert_type)

    # 訊號 D（spec 014）：均線觸價通知（週／月／季／半年／年線）
    # ------------------------------------------------------------------
    # 這是**額外一段**，不是上方任何邏輯的替換。上方六種告警走 5 分線即時
    # 路徑（現貨；刻意設計，見 CLAUDE.md 監控段），均線則取自日線表（3.5 段
    # 已讀入 ma_ctx）——年線需要 240 根**日線**，5 天的 5 分線（約 270 根
    # 5 分鐘棒）算不出來。兩條資料路徑並存；**嚴禁**把上方的 fetch_stock_data
    # 改成日線（會使既有六種告警全部改判、行為徹底改變）。
    check_ma_touch_alerts(ticker, alert_mgr, instrument,
                          latest_bar=latest_bar, prev_bar=prev_bar,
                          latest_time=latest_time, is_futures=is_futures,
                          mock_prefix=mock_prefix, intraday_note=intraday_note,
                          recorder=recorder, ma_ctx=ma_ctx,
                          session_bars=session_window(df, latest_idx))

    # spec 015：本輪紀錄一次寫回（單次檔案 I/O）。總開關關閉時為 no-op。
    recorder.flush()


# `ma_ctx` 參數的「未提供」哨兵。不能用 None——None 是 build_ma_context 的
# **合法回傳值**（功能關閉／期貨／日線表不可用），兩者混用會讓已經算過且
# 判定為 None 的情形被重算一次，日線表讀取失敗的提示因而印兩遍。
_MA_CTX_UNSET = object()


def build_ma_context(ticker, instrument, *, latest_time, is_futures: bool,
                     price: float):
    """
    建立本輪的均線脈絡：**讀一次**日線表，算出各線均線值與可附加於推播訊息
    尾端的「均線現況」區塊。

    回傳 `{"periods", "ma_set", "snapshot"}`，或在下列情形回傳 `None`
    （呼叫端一律以 `if ctx` 判斷，不需分辨原因）：

      - 總開關關閉或全線關閉 → **完全短路，不讀日線表**（SC-001 第二層）
      - 期貨標的 → FR-010：連續表經 back-adjust，早年價位與當年真實市價脫節
        （spec 011 的核心問題），其「年線」在價位語意上不可靠。
        **這也是期貨推播不附均線現況的原因**——一個語意不可靠的價位放進
        訊息裡，比不放更糟：使用者無從得知它不可靠。
      - 日線表讀取失敗／不存在／為空 → 印提示後略過（FR-012：不中斷其他標的）

    時基刻意混合（spec 014 FR-002／FR-003）：**均線**取自 DB 日線表（已收盤），
    **比較價／乖離基準**為呼叫端傳入的 5 分線已收盤棒收盤價。
    """
    periods = cfg.alerts.enabled_periods()
    ema_spans = cfg.alerts.enabled_ema_spans()
    if not periods and not ema_spans:
        return None

    if is_futures:
        return None

    from db_security import safe_load_db_data, table_name_for
    from instruments import equity_instrument
    import ma_lines

    inst = instrument if instrument is not None else equity_instrument(ticker)
    try:
        daily = safe_load_db_data(DB_PATH, table_name_for(inst, "daily"))
    except Exception as e:
        # FR-012：不得中斷其他標的的監控
        print(f"提示：{ticker} 均線通知略過——日線表讀取失敗（{e}）。")
        return None

    if daily is None or daily.empty or 'close' not in daily.columns:
        print(f"提示：{ticker} 均線通知略過——日線資料不存在或為空（請先執行 run_ingestion）。")
        return None

    # FR-002：僅使用已收盤日線。盤中執行時 DB 內最新日線本就是前一交易日
    # （ingestion 排程於收盤後執行），但收盤後執行的情境可能已含當日，
    # 故明確排除「與比較價同一交易日」的那一根。
    daily_close = daily['close']
    today = pd.Timestamp(latest_time).normalize()
    daily_close = daily_close[daily_close.index.normalize() < today]

    ma_set = ma_lines.compute_ma_set(daily_close, periods)
    # EMA 與 SMA 共用同一份日線快照（每輪只讀一次的理由同上）；
    # 只進現況區塊，刻意不放進 ma_set——後者是跌破判定的輸入。
    ema_set = ma_lines.compute_ema_set(daily_close, ema_spans)
    return {
        "periods": periods,
        "ma_set": ma_set,
        "ema_set": ema_set,
        "snapshot": ma_lines.format_ma_snapshot(ma_set, periods, price, ema_set),
    }


def check_ma_touch_alerts(ticker, alert_mgr, instrument, *,
                          latest_bar, prev_bar, latest_time,
                          is_futures: bool, mock_prefix: str, intraday_note: str,
                          recorder=None, ma_ctx=_MA_CTX_UNSET, session_bars=None):
    """
    均線觸價通知（spec 014）：股價向下穿越週／月／季／半年／年線時推播。

    均線值與「均線現況」區塊由 `build_ma_context` 提供；呼叫端已建好時以
    `ma_ctx` 傳入（`check_new_signals` 的路徑），未提供則自行建立。

    穿越判定掃描 `session_bars`（`session_window` 的產物：當日全部已收盤棒＋
    前一根），不只最後兩根——見 `session_window` 的 2026-12 修正說明。
    未提供時退回 [prev_bar, latest_bar] 兩根（相容直接呼叫的舊用法）。
    訊息的時間／價格／乖離取**跌破那根**；跌破棒不是最新棒時另附「現價」行，
    跌破就在最新棒時訊息與修正前逐字相同。

    去重粒度為「每標的每線每**交易日**至多一則」——`bar_time` 填交易日而非
    K 線時間戳。這與六種結構告警（填 K 線時間戳、每根至多一則）**刻意不同**：
    均線在同一交易日內是常數，同一天內的多次穿越指的是同一件事。
    **請勿為了「一致」而把兩者統一。**
    """
    if recorder is None:
        recorder = _NullRecorder()

    if ma_ctx is _MA_CTX_UNSET:
        ma_ctx = build_ma_context(ticker, instrument, latest_time=latest_time,
                                  is_futures=is_futures,
                                  price=float(latest_bar['close']))
    if ma_ctx is None:
        return

    import ma_lines
    from instruments import equity_instrument

    inst = instrument if instrument is not None else equity_instrument(ticker)
    inst_label = instrument_label(ticker, inst)

    periods = ma_ctx["periods"]
    ma_set = ma_ctx["ma_set"]
    ma_note = ma_ctx["snapshot"]

    if session_bars is None:
        session_bars = pd.DataFrame([prev_bar, latest_bar])

    crosses = ma_lines.find_cross_below_bars(session_bars['close'], ma_set)

    trade_date = pd.Timestamp(latest_time).date()
    price = float(latest_bar['close'])

    for name in ma_lines.ordered_line_names({k: periods[k] for k in crosses}):
        ma_value = ma_set[name]
        alert_type = ma_lines.alert_type_for(name)
        cross_time = crosses[name]
        cross_bar = session_bars.loc[cross_time]
        cross_price = float(cross_bar['close'])
        # spec 015：偵測當下即記錄（**在去重判定之前**，FR-001）。
        # timeframe 標 daily：其 bar_time 為交易日、去重粒度亦為每日一則
        # （與六種結構告警的每根一則刻意不同，見本函式 docstring）。
        # 記錄的是跌破那根——修正前跌破棒恆為最新棒，語意不變。
        recorder.record(ticker, trade_date, alert_type, "daily", cross_bar)
        # bar_time 填交易日 → 既有主鍵天然保證「每標的每線每日至多一則」
        if is_alert_already_sent(ticker, trade_date, alert_type):
            continue
        dev = ma_lines.deviation_pct(cross_price, ma_value)
        label = ma_lines.line_label(name)
        # 跌破發生在較早的棒（輪詢之間）時，收件者需要知道「現在」在哪；
        # 跌破就在最新棒時不加這行，訊息與修正前逐字相同。
        now_line = "" if cross_time == latest_time else f"現價: {price:.2f}（{latest_time}）\n"
        # 「{label} ({period} 日)」與「乖離:」兩欄標示**觸發的是哪條線**，
        # 與尾端全線現況區塊為主從關係——現況區塊刻意不使用同樣字樣。
        msg = (f"<b>【跌破{label}】</b>\n標的: {inst_label}\n時間: {cross_time}\n"
               f"價格: {cross_price:.2f}\n{label} ({periods[name]} 日): {ma_value:.2f}\n"
               f"乖離: {dev:+.2%}\n{now_line}"
               f"說明: 股價向下觸及或跌破{label}，請評估後續。")
        if alert_mgr.send_alert(mock_prefix + msg + ma_note + intraday_note):
            mark_alert_as_sent(ticker, trade_date, alert_type)
            recorder.mark_notified(ticker, trade_date, alert_type)


def build_sample_ma_snapshot() -> str:
    """
    `--test-alert` 用的均線現況**樣本**區塊（固定假值，不取行情、不讀 DB）。

    為什麼測試訊息要附這個：自 2026-09-01 起每則推播都帶均線現況區塊，而該區塊
    含分隔線與全形括號——它在 LINE 上排版正不正常，**只有實機收得到才知道**。
    `--test-alert` 的用途是「驗證推播管道運作正常」，新格式顯示不正常就不算正常，
    故納入。真實行情不在此處取：測試指令必須能在沒有 DB、沒有網路的環境跑完。

    總開關關閉時回傳空字串——測試訊息的長相隨之回到擴充前，與正式推播一致。
    """
    import ma_lines

    periods = cfg.alerts.enabled_periods()
    ema_spans = cfg.alerts.enabled_ema_spans()
    if not periods and not ema_spans:
        return ""

    # 固定樣本：比較價 100，各線依序略低於它（乖離由 +1% 起逐線遞增），
    # 使每條線（含 EMA）的數值互不相同，排版錯位時一眼看得出來。
    price = 100.0
    ordered = ma_lines.ordered_line_names(periods)
    ma_set = {name: price / (1 + 0.01 * (i + 1)) for i, name in enumerate(ordered)}
    ema_set = {span: price / (1 + 0.01 * (len(ordered) + i + 1))
               for i, span in enumerate(ema_spans)}

    return (ma_lines.format_ma_snapshot(ma_set, periods, price, ema_set)
            + "\n（上方為固定樣本值，非真實行情——本訊息僅測試推播管道與排版）")


def report_test_alert_result(alert_mgr, sent: bool) -> int:
    """
    回報 --test-alert 的真實結果並決定結束碼。

    此指令的用途是「驗證推播管道是否配置正確」，因此在完全沒配置時**必須失敗**：
    一個在無配置環境下仍然通過的驗證等於沒有驗證（judgment-rubrics.md 第 5 節）。
    不能以 send_alert 的回傳值判定成敗——Mock 模式同樣回傳 True（alerts.py），
    真假成功在回傳值上無法區分，故改看 AlertManager 的管道旗標。

    結束碼：0=已送出、1=管道未配置（Mock）、2=已配置但送出失敗。
    """
    if alert_mgr.is_mock:
        print("\n✗ 推播管道未配置：本次並未送出任何訊息（上方僅為 Mock 輸出）。")
        print("  下列任一組配置完整即可啟用——")
        if not alert_mgr.line_enabled:
            print("    - LINE：LINE_CHANNEL_ACCESS_TOKEN + LINE_TO")
        if not alert_mgr.tg_enabled:
            print("    - Telegram：TELEGRAM_TOKEN + TELEGRAM_CHAT_ID")
        return 1

    channels = "、".join(
        [n for n, on in (("LINE", alert_mgr.line_enabled),
                         ("Telegram", alert_mgr.tg_enabled)) if on]
    )
    if sent:
        print(f"\n✓ 測試訊息已送出（管道：{channels}）。請確認實際收到。")
        return 0
    print(f"\n✗ 管道已配置（{channels}）但送出失敗，請檢查權杖有效性與網路連線。")
    return 2


def main():
    parser = argparse.ArgumentParser(description="TrendPoint - Live Signal Monitor")
    parser.add_argument("--test-alert", action="store_true", help="發送一筆測試訊息驗證通知管道配置")
    parser.add_argument("--once", action="store_true", help="僅執行單次訊號檢測，不進行循環輪詢")
    parser.add_argument("--interval", type=int, default=60, help="即時輪詢檢查間隔秒數 (預設 60 秒)")
    parser.add_argument("--backfill-only", action="store_true",
                        help="僅回填既有告警紀錄的事後表現（spec 015），不取數、不推播")
    args = parser.parse_args()

    # 初始化去重資料表
    init_sent_alerts_db(DB_PATH)

    # spec 015：只回填、不取數、不推播。回填僅讀既有日線表，
    # 不發出任何對外資料請求（SC-012 的驗收入口）。
    if args.backfill_only:
        print("開始回填事後表現紀錄...")
        changed = run_outcome_backfill()
        print(f"回填完畢（變更 {changed} 列）。")
        return
    
    # 建立通知管理器
    alert_mgr = AlertManager()

    # 1. 執行測試發送
    if args.test_alert:
        print("開始執行推播測試...")
        # 訊息本身不再宣稱「已成功配置」——那句話在 Mock 模式下同樣會印出，
        # 等於未送出卻聲稱成功。改為條件句，成立與否由收件端自證。
        test_msg = ("<b>【TrendPoint 系統測試】</b>\n這是一筆來自系統的測試警報。\n"
                    "若您收到這則訊息，表示推播管道運作正常。")
        test_msg += build_sample_ma_snapshot()
        sent = alert_mgr.send_alert(test_msg)
        return report_test_alert_result(alert_mgr, sent)

    # 2. 執行單次檢測（spec 003：全 instrument——現貨 + 期貨）
    if args.once:
        print("開始單次實時訊號檢測...")
        run_outcome_backfill()      # spec 015：輪詢開始時順帶回填（無新排程）
        for inst in REGISTRY.all():
            check_new_signals(inst.id, alert_mgr, instrument=inst)
        print("單次檢測執行完畢。")
        return

    # 3. 執行輪詢監控循環
    print(f"開啟實時監控輪詢中... 檢查間隔: {args.interval} 秒。按 Ctrl+C 結束。")
    try:
        while True:
            run_outcome_backfill()  # spec 015：每輪開始時順帶回填（無新排程）
            for inst in REGISTRY.all():
                try:
                    check_new_signals(inst.id, alert_mgr, instrument=inst)
                except Exception as e:
                    print(f"錯誤：監控標的 {inst.id} 時發生未預期錯誤: {e}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n監控循環已終止。")

if __name__ == "__main__":
    # main() 於 --test-alert 路徑回傳結束碼；其餘路徑回傳 None（= 結束碼 0）。
    # 沒有 sys.exit 的話「管道未配置」在 CI 依然是綠的，等於白做。
    sys.exit(main())
