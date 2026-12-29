import bisect
from datetime import datetime, time, timedelta
from typing import Dict, Tuple
from dataclasses import dataclass
import math
import pyqtgraph as pg

from vnpy.chart.base import BAR_WIDTH, PEN_WIDTH, to_int, DOWN_COLOR, UP_COLOR, YELLOW_COLOR, WHITE_COLOR, BLUE_COLOR, \
    GREEN_COLOR, ORANGE_COLOR, RED_COLOR, SPRING_GREEN_COLOR, \
    GREY_COLOR, IV_RANGE_WIDTH
from vnpy.chart.item import (
    ChartItem, make_axis_tag, place_axis_tag, SIGMA_STEPS, make_sigma_pen,
    draw_step_level,
)
from vnpy.trader.constant import OptionPrevIvType, Interval, Exchange
from vnpy.trader.database import get_database
from vnpy.trader.utility import jpx_market_open
from vnpy.trader.database import DB_TZ
from vnpy.trader.ui import QtCore, QtGui
from vnpy.trader.object import BarData
from vnpy.chart.manager import BarManager
from vnpy_optionmaster.engine import OptionEngine
from vnpy_optionmaster.base import APP_NAME as OPTION_APP_NAME


# 前日比IVの0の線（エントリー判定の前日比IVと同じ色）
ZERO_LINE_COLOR = (170, 170, 170)
# 日経VIの線（エントリー判定の日経VIと同じ色 #ff40ff）
VI_COLOR = (255, 64, 255)
# VI 1限月の線（OptionMaster の各チャートと同じ薄いピンク #ffb0ff）
VI_M1_COLOR = (255, 176, 255)


class IvAxisItem(pg.AxisItem):
    """前日比IVの目盛り。見える幅が狭いうちは0.5刻みで数値を振る。

    既定の自動刻みだと1.0や2.0刻みになって、0.5pt単位の動きが読みにくい。
    エントリー判定の前日比IVと同じ刻みに揃える。幅が広いとき（基準N日前を
    大きくしたときなど）は、数値が潰れないよう自動に戻す。
    """

    # 0.5刻みで出してよい見える幅（IVポイント）。これを超えたら自動。
    HALF_STEP_SPAN: float = 14.0

    def tickSpacing(self, minVal: float, maxVal: float, size: float) -> list:
        if abs(maxVal - minVal) <= self.HALF_STEP_SPAN:
            return [(0.5, 0.0)]
        return super().tickSpacing(minVal, maxVal, size)


@dataclass
class IvDrawItem:
    value: float
    pen: QtGui.QPen
    brush: QtGui.QBrush


class IvItem(ChartItem):
    """"""

    # --- IV expansion entry signal (▲) ---------------------------------------
    # A genuine vol bid lifts ATM IV *and* both wings together; a 騙し is one
    # wing moving alone, or a 行使価格変更 step (the tracked Δ0.1 strike rolls
    # and the series jumps 1.0-1.9 IV pts for no vol reason). Thresholds are
    # calibrated on nk-2610 10m bars, 2026-08-13 → 09-12. See
    # _update_entry_labels for the rule and _roll_adjusted for the roll fix.
    SIGNAL_LOOKBACK_MINUTES: int = 60
    SIGNAL_ATM_RISE: float = 0.30       # ATM IV pts over the lookback
    SIGNAL_WING_RISE: float = 0.20      # each wing, roll-adjusted
    SIGNAL_HOLD_BARS: int = 3           # bars the rule must hold before ▲
    SIGNAL_VOLUME_PER_10MIN: float = 20.0
    SIGNAL_OPEN_SKIP_MINUTES: int = 30  # ignore the reopen repricing
    SIGNAL_DAY_SESSION_ONLY: bool = True    # night signals lost 4 of 5

    # --- ピン留め線（固定行使価格） --------------------------------------------
    # 系列 → 使う銘柄の種別。ATM は同じ行使価格の C と P の平均（前日側の
    # ATM IV と同じ作り方）。
    PIN_SERIES: Dict[str, tuple[str, ...]] = {
        "atm": ("C", "P"), "put": ("P",), "call": ("C",),
        "p2": ("P",), "c2": ("C",),
    }

    def __init__(self, manager: BarManager):
        """"""
        super().__init__(manager)

        self.base_pen: QtGui.QPen = pg.mkPen(color=WHITE_COLOR, width=PEN_WIDTH)
        # σ線（エントリー判定の前日比IVと同じ: 白の破線、±0.5σ は濃く、
        # ±1.0σ 以上は薄く）。
        self.sigma_half_pen: QtGui.QPen = make_sigma_pen(
            WHITE_COLOR, 0.75, QtCore.Qt.PenStyle.DashLine
        )
        self.sigma_step_pen: QtGui.QPen = make_sigma_pen(
            WHITE_COLOR, 0.55, QtCore.Qt.PenStyle.DashLine
        )
        # 基準が切り替わった足の区切り線。株価チャートの市場時間線と同じ
        # グレーの破線にして、IVの線と混ざらないようにする。
        self.session_pen: QtGui.QPen = pg.mkPen(color=GREY_COLOR, width=PEN_WIDTH)
        self.session_pen.setStyle(QtCore.Qt.DashLine)

        # 0の線: 灰色の実線。黄色の点線だと Δ0.08 C（黄）やσの白い破線と
        # 紛れ、足ごとの短い線分では点の模様も途切れて見えにくかった。
        # 棒・線を描いた後に重ねるので、棒の下に隠れない。
        self.zero_pen: QtGui.QPen = pg.mkPen(color=ZERO_LINE_COLOR, width=1.5)
        self.zero_pen.setCosmetic(True)

        # delta 0.15P/0.08C pens/brushes — distinct hues so they stand out from eris bars
        self.delta002_p_pen: QtGui.QPen = pg.mkPen(color=BLUE_COLOR, width=PEN_WIDTH)
        self.ask_pen: QtGui.QPen = pg.mkPen(color=DOWN_COLOR, width=PEN_WIDTH)
        self.atm_pen: QtGui.QPen = pg.mkPen(color=WHITE_COLOR, width=PEN_WIDTH)
        self.bid_pen: QtGui.QPen = pg.mkPen(color=RED_COLOR, width=PEN_WIDTH)
        self.delta002_c_pen: QtGui.QPen = pg.mkPen(color=YELLOW_COLOR, width=PEN_WIDTH)

        self.delta002_p_brush: QtGui.QBrush = pg.mkBrush(color=BLUE_COLOR)
        self.ask_brush: QtGui.QBrush = pg.mkBrush(color=DOWN_COLOR)
        self.atm_brush: QtGui.QBrush = pg.mkBrush(color=WHITE_COLOR)
        self.bid_brush: QtGui.QBrush = pg.mkBrush(color=RED_COLOR)
        self.delta002_c_brush: QtGui.QBrush = pg.mkBrush(color=YELLOW_COLOR)

        # ATM の面の上下（滑りを除いた、ボラ水準そのものの前日比）。
        # インプライドボラティリティカーブの IV分解 と同じ緑。
        self.atm_level_pen: QtGui.QPen = pg.mkPen(color=SPRING_GREEN_COLOR, width=PEN_WIDTH)
        self.atm_level_brush: QtGui.QBrush = pg.mkBrush(color=SPRING_GREEN_COLOR)
        # 先物σ。0σ の線と同じ黄色（エントリー判定のσの棒とも同じ色）。
        self.sigma_pen: QtGui.QPen = pg.mkPen(color=YELLOW_COLOR, width=PEN_WIDTH)
        self.sigma_brush: QtGui.QBrush = pg.mkBrush(color=YELLOW_COLOR)
        # 日経VIの前日比（VIポイント）。エントリー判定と同じマゼンタ。
        self.vi_pen: QtGui.QPen = pg.mkPen(color=VI_COLOR, width=PEN_WIDTH)
        self.vi_brush: QtGui.QBrush = pg.mkBrush(color=VI_COLOR)
        # VI 1限月（1限月のオプションだけで計算したVI）の前日比
        self.vi_m1_pen: QtGui.QPen = pg.mkPen(color=VI_M1_COLOR, width=PEN_WIDTH)
        self.vi_m1_brush: QtGui.QBrush = pg.mkBrush(color=VI_M1_COLOR)

        self.iv_ranges: dict[tuple[int, int], tuple[float, float]] = {}

        self.prev_iv_type: OptionPrevIvType = OptionPrevIvType.SAME_STRIKE

        # 何営業日前の引けと比べるか。1 = 直近の引け。
        # 比較先は常に「前日の引け」。何営業日前かを選ぶ設定は廃止した。
        self.prev_days_back: int = 1

        # 基準日の取り方。
        #   True  … 全バー共通で1本に固定（現在から prev_days_back 本前の引け）。
        #           履歴も今日も同じ0基準に並ぶので、そのまま数日〜数週間の
        #           IV水準のトレンドになる。
        #   False … 各足がそれぞれの前日（エントリー判定と同じ「前日比」）。
        #           1日の中の動きは正確だが、毎日0から描き直されるため、
        #           日をまたいだ水準の動きは見えない。
        self.fixed_reference: bool = True

        # Whether the delta 0.15P/0.08C (d002) put/call IV series are drawn and
        # included in the y-range. Toggled from the chart toolbar checkbox.
        # Δ0.15P/0.08C はプット・コールを別々に切り替える（Δ0.1 と同じ扱い）。
        self.show_delta002_put: bool = True
        self.show_delta002_call: bool = True

        # Whether to annotate strike-roll bars with a "prev|now" strike label
        # (e.g. "55000|56000"). Toggled from the chart toolbar checkbox.
        self.show_strike_roll: bool = False

        # Bars, drawn the same way as the エントリー判定 chart: translucent
        # fill + solid outline, shortest bar in front. Series can be hidden and
        # the fill weight is adjustable from the toolbar.
        self.fill_alpha: float = 0.45
        self.show_atm: bool = True
        self.show_put: bool = True
        self.show_call: bool = True
        self.show_atm_level: bool = True
        self.show_sigma: bool = False
        self.show_vi: bool = True
        self.show_vi_m1: bool = True
        # True: 棒ではなく線で描く（エントリー判定の「線」と同じ）。
        self.line_mode: bool = True
        # (列名, 基準時刻) → その時点の日経VI / VI 1限月（前日比の引く相手）
        self._prev_vi_cache: Dict[tuple[str, datetime], "float | None"] = {}

        # Value labels drawn beside each series' latest point (pg.TextItem,
        # created lazily once the item has a ViewBox).
        self._value_labels: Dict[str, pg.TextItem] = {}

        # 先物の現在値が 0σ（前日の引け）から何σ離れているかのラベル。
        # 先物パネルと同じ値を、IVを見ながら読めるようにここにも出す。
        self._now_sigma_label: "pg.TextItem | None" = None

        # Reusable pool of strike-roll labels (pg.TextItem), positioned at the
        # visible roll bars each paint.
        self._roll_labels: list[pg.TextItem] = []

        # Reusable pool of σ-level labels (±0.5σ, ±1.0σ …) placed at the right
        # edge next to the latest bar's ATM-IV band lines.
        self._sigma_labels: list[pg.TextItem] = []

        # Reusable pool of per-bar value labels: only the outermost of the
        # three series per bar, so overlapping bars never stack three numbers.
        self._extreme_labels: list[pg.TextItem] = []

        # Reusable pool of ▲ entry-signal labels (IV expansion confirmed on
        # ATM + both wings), and the toggle for them.
        self._entry_labels: list[pg.TextItem] = []
        self.show_entry_signal: bool = True

        # Eris IV data
        self.eris_p_strike: Dict[int, int] = {}
        self.eris_c_strike: Dict[int, int] = {}
        self.eris_a_strike: Dict[int, int] = {}

        self.eris_p_delta: Dict[int, float] = {}
        self.eris_c_delta: Dict[int, float] = {}

        self.eris_p_iv: Dict[int, float] = {}
        self.eris_c_iv: Dict[int, float] = {}

        # Delta 0.15P/0.08C IV data
        self.delta002_p_strike: Dict[int, int] = {}
        self.delta002_c_strike: Dict[int, int] = {}

        self.delta002_p_delta: Dict[int, float] = {}
        self.delta002_c_delta: Dict[int, float] = {}

        self.delta002_p_iv: Dict[int, float] = {}
        self.delta002_c_iv: Dict[int, float] = {}

        self.atm_iv: Dict[int, float] = {}

        # ATM の面の上下だけのIV（bar.atm_level_iv）の前日比。
        #   前日比IV ＝ 面の上下 ＋ 滑り
        # のうち、先物がスマイル上を滑っただけの見かけの変化（滑り）を除いた
        # 分。プラスなら今日そのものボラが買われている。
        self.atm_level_iv: Dict[int, float] = {}

        # 先物が 0σ（前日終値）から何σ離れているか。IVではないが、滑りは
        # これにほぼ比例するので、同じ物差しに並べて見比べられるようにする。
        # 足の中の値だけで出せるので、DBの列は要らない。
        self.sigma_values: Dict[int, float] = {}
        # 先物σを描く高さ。σ × IVの1σ（ATM IV / √252、σ帯と同じ物差し）。
        # 先物 −1.0σ が IV の −1.0σ帯に乗る。約分すると先物の前日比(%)。
        # 数字（札・情報）は sigma_values（σ）のまま出す。
        self.sigma_plot: Dict[int, float] = {}
        self.n225_vi: Dict[int, float] = {}
        self.n225_vi_m1: Dict[int, float] = {}

        # 各足が 0 の基準にしている日足スナップショットの時刻。ここが1本前と
        # 変わった足で、バーが0から描き直される。
        self.prev_ref_dates: Dict[int, datetime] = {}
        # 基準固定とは関係なく、その足が本来くらべる引けの時刻。基準固定の
        # ときに「0 がどこに置かれているか」の線を引く位置を出すのに使う。
        self.own_ref_dates: Dict[int, datetime] = {}
        # atm_iv 年率から日率に変換
        self.atm_iv_daily: Dict[int, float] = {}

        # Retry tracking: if init produced all-zero values (prev-day data
        # not yet loaded), allow re-init on next access
        self._last_init_attempt: datetime | None = None

        # Y範囲の直しを1回だけ予約するための印（_ensure_y_range 参照）
        self._pending_y_range: bool = False

        # --- デルタ線 / ピン留め線（エントリー判定と同じ切替） -------------
        # デルタ線: 足ごとにその時のΔで選び直した行使価格の前日比（従来の線）。
        # ピン留め線: 最新の足の行使価格に固定し、その銘柄の前日比を追う
        # （IV時系列チャートのピン留めと同じ考え方）。どの系列を出すかは
        # show_atm / show_put / … に従い、こちらは線の種類を選ぶ。
        self.show_delta_lines: bool = False
        self.show_pinned: bool = True
        # 系列 → 固定した行使価格（キャッシュを作り直すときに付け直す）
        self._pin_strikes: Dict[str, int] = {}
        # 銘柄(vt_symbol) → {15分足の開始時刻: IV(%)}（DBの15m足）と並べた時刻
        self._pin_iv: Dict[str, Dict[datetime, float]] = {}
        self._pin_times: Dict[str, list[datetime]] = {}
        self._pin_key: tuple | None = None
        # 系列 → {足の番号: 前日比}、{足の番号: IV(%)}
        self.pin_diff: Dict[str, Dict[int, float]] = {s: {} for s in self.PIN_SERIES}
        self.pin_raw: Dict[str, Dict[int, float]] = {s: {} for s in self.PIN_SERIES}


    def get_prev_day_option_iv(self, vt_symbol: str, prev_iv_type: OptionPrevIvType, put_strike: int, call_strike: int,
                    atm_strike: int, dt: datetime) -> tuple[float, float, float]:
        op_month = vt_symbol.split('.')[0]
        main_engine = self._manager.main_engine
        option_engine: OptionEngine | None = main_engine.get_engine(OPTION_APP_NAME)

        if option_engine:
            p_iv, c_iv, a_iv = option_engine.get_prev_day_option_iv(
                op_month,
                prev_iv_type,
                put_strike,
                call_strike,
                atm_strike,
                dt,
                self.prev_days_back
            )
            return p_iv, c_iv, a_iv
        else:
            return 0.0, 0.0, 0.0

    def get_prev_day_n225_vi(self, dt: datetime) -> float:
        main_engine = self._manager.main_engine
        option_engine: OptionEngine | None = main_engine.get_engine(OPTION_APP_NAME)

        if option_engine:
            n225_vi = option_engine.get_prev_day_n225_vi(dt)
            return n225_vi
        else:
            return 0.0


    def _prev_vi(
        self, ref: "datetime | None", now: datetime, field: str = "n225_vi"
    ) -> "float | None":
        """その足の基準（前日の引けの日足スナップショット）時点の日経VI。

        オプションIVと同じ基準で引くので、基準固定 OFF なら各足の前日、
        ON なら直近の引けの VI になる。値は先物の足に記録されている
        n225_vi から、基準時刻より前の最後の値を使う（OptionMaster の
        前日VI（nk-vin1）は DB に無いことがあり、当てにできない）。
        チャートの足が基準より新しいときだけ DB の分足を読む。
        field に "n225_vi_m1" を渡すと VI 1限月を同じ引き方で返す。
        """
        if ref is None:
            ref = self.reference_datetime(now)
            if ref is None:
                return None
        key: tuple[str, datetime] = (field, ref)
        if key in self._prev_vi_cache:
            return self._prev_vi_cache[key]

        value: "float | None" = None
        bars = self._manager.get_all_bars()
        first_dt = bars[0].datetime if bars else None
        if bars and first_dt < ref:
            # 足は時刻順。基準より前の最後の足から、VI のある足をさかのぼる
            times = [bar.datetime for bar in bars]
            i: int = bisect.bisect_left(times, ref) - 1
            while i >= 0:
                vi = getattr(bars[i], field, 0)
                if vi:
                    value = vi
                    break
                i -= 1
        if value is None and bars:
            # チャートの足より前の基準: 先物の分足を DB から読む
            try:
                minute_bars = get_database().load_bar_data(
                    symbol=bars[0].symbol, exchange=bars[0].exchange,
                    interval=Interval.MINUTE,
                    start=ref - timedelta(days=4), end=ref,
                )
            except Exception:
                minute_bars = []
            for bar in reversed(minute_bars):
                if bar.datetime < ref and getattr(bar, field, 0):
                    value = getattr(bar, field)
                    break

        self._prev_vi_cache[key] = value
        return value

    def _should_reinit(self) -> bool:
        """Check if cache should be cleared and re-initialized."""
        if not self.eris_p_iv:
            return False
        # If majority of values are zero, data was likely incomplete at init
        values = list(self.eris_p_iv.values())
        if not values:
            return False
        zero_count = sum(1 for v in values if v == 0)
        if zero_count / len(values) < 0.5:
            return False  # enough non-zero values, don't reinit
        # Rate-limit retries
        now_dt = datetime.now(DB_TZ)
        if self._last_init_attempt is not None:
            if (now_dt - self._last_init_attempt).total_seconds() < 5:
                return False
        return True

    def _clear_cache(self) -> None:
        """Clear all cached IV dicts to force re-initialization."""
        self.eris_p_iv.clear()
        self.eris_c_iv.clear()
        self.eris_p_strike.clear()
        self.eris_c_strike.clear()
        self.eris_p_delta.clear()
        self.eris_c_delta.clear()
        self.eris_a_strike.clear()
        self.delta002_p_iv.clear()
        self.delta002_c_iv.clear()
        self.delta002_p_strike.clear()
        self.delta002_c_strike.clear()
        self.delta002_p_delta.clear()
        self.delta002_c_delta.clear()
        self.atm_iv.clear()
        self.atm_level_iv.clear()
        self.sigma_values.clear()
        self.sigma_plot.clear()
        self.prev_ref_dates.clear()
        self.own_ref_dates.clear()
        self.atm_iv_daily.clear()
        self.n225_vi.clear()
        self.n225_vi_m1.clear()
        self._prev_vi_cache.clear()
        self.iv_ranges.clear()
        self._clear_pinned()

    def _clear_pinned(self) -> None:
        """ピン留め線の値を捨てる（行使価格も次の計算で付け直す）。
        DBから読んだ15分足（_pin_iv）は、銘柄が同じなら使い回す。"""
        self._pin_strikes = {}
        for values in self.pin_diff.values():
            values.clear()
        for values in self.pin_raw.values():
            values.clear()

    # ------------------------------------------------------------ ピン留め線
    @staticmethod
    def _pin_vt_symbol(vt_symbol: str, cp: str, strike: int) -> str:
        """先物 nk-2612.JPX → オプション nk-2612-P-45000.JPX"""
        return f"{vt_symbol.split('.')[0]}-{cp}-{int(strike)}.JPX"

    def _pin_symbols(self, vt_symbol: str) -> set[str]:
        return {
            self._pin_vt_symbol(vt_symbol, cp, strike)
            for series, strike in self._pin_strikes.items()
            for cp in self.PIN_SERIES[series]
        }

    def _anchor_pinned(self, bar: BarData) -> None:
        """行使価格を最新の足に固定する。ATM はデルタ線と同じく先物を
        1,000円に丸めた行使価格。"""
        strikes: Dict[str, int] = {
            "atm": round(bar.close_price / 1000) * 1000,
            "put": bar.eris_p_strike, "call": bar.eris_c_strike,
            "p2": bar.delta002_p_strike, "c2": bar.delta002_c_strike,
        }
        self._pin_strikes = {s: int(k) for s, k in strikes.items() if k}

    def _load_pinned_iv(self, vt_symbol: str, first_dt: datetime) -> None:
        """固定した銘柄の15分足IV(%)をDBから読む（表示期間すべて）。

        DBの load_option_data は全銘柄を返すので、要る銘柄だけ残す。
        同じ銘柄の組で読み直すときは、前回の最後の時刻から読むだけにする
        （形成中の15分足は毎分上書きされているので、そこも読み直しになる）。
        """
        symbols: set[str] = self._pin_symbols(vt_symbol)
        now: datetime = datetime.now(DB_TZ)
        start: datetime = first_dt - timedelta(minutes=15)

        key: tuple = (frozenset(symbols), start)
        if key == self._pin_key and any(self._pin_iv.values()):
            last: datetime = max(max(v) for v in self._pin_iv.values() if v)
            query_start: datetime = last
        else:
            self._pin_key = key
            self._pin_iv = {}
            query_start = start

        # 銘柄ごとに読む（symbol, exchange, interval, datetime の索引が効く）。
        # load_option_data は全銘柄の行を返すので重く、表示期間全体には使えなかった。
        database = get_database()
        for vt in symbols:
            symbol: str = vt.rsplit(".", 1)[0]
            try:
                bars = database.load_bar_data(
                    symbol=symbol, exchange=Exchange.JPX, interval=Interval.MINUTE15,
                    start=query_start, end=now,
                )
            except Exception:
                bars = []
            for option_bar in bars:
                if option_bar.iv:
                    self._pin_iv.setdefault(vt, {})[option_bar.datetime] = (
                        option_bar.iv * 100.0
                    )
        self._pin_times = {s: sorted(v) for s, v in self._pin_iv.items()}

    def _bar_window(self, ix: int) -> tuple[datetime, datetime] | None:
        """ix 本目の足に入る15分足の範囲 [lo, end)。その中の最後の15分足を使う。"""
        def aware(value: datetime) -> datetime:
            # DBの15分足は DB_TZ 付き。足の時刻に tz が無ければ合わせる。
            return value.replace(tzinfo=DB_TZ) if value.tzinfo is None else value

        bar = self._manager.get_bar(ix)
        if bar is None:
            return None
        dt: datetime = aware(bar.datetime)
        next_bar = self._manager.get_bar(ix + 1) if ix + 1 < self._manager.get_count() else None
        if next_bar is not None:
            end: datetime = aware(next_bar.datetime)
        else:
            prev_bar = self._manager.get_bar(ix - 1) if ix > 0 else None
            gap: timedelta = timedelta(minutes=15)
            if prev_bar is not None:
                step: timedelta = dt - aware(prev_bar.datetime)
                if timedelta(0) < step <= timedelta(days=1):
                    gap = step
            end = dt + gap
        lo: datetime = dt.replace(minute=dt.minute - dt.minute % 15, second=0, microsecond=0)
        return lo, end

    def _pin_db_iv(self, symbol: str, lo: datetime, end: datetime) -> float | None:
        times = self._pin_times.get(symbol)
        if not times:
            return None
        j: int = bisect.bisect_left(times, end) - 1
        if j < 0 or times[j] < lo:
            return None
        return self._pin_iv[symbol][times[j]]

    def _live_iv(self, symbol: str) -> float | None:
        """OptionMaster が持っている今のIV(%)。"""
        option_engine = self._manager.main_engine.get_engine(OPTION_APP_NAME)
        if not option_engine:
            return None
        instrument = option_engine.get_instrument(symbol)
        iv = getattr(instrument, "mid_impv", 0) if instrument is not None else 0
        return iv * 100.0 if iv else None

    def _compute_pinned(self, ix: int, ref_dt: datetime, live: bool) -> None:
        """ix 本目のピン留め線の IV と前日比を計算する。

        前日比はデルタ線と同じ: 同じ行使価格の前日の引け（基準固定なら
        直近の引け）との差。live なら形成中の足として、チェーンの今のIVを使う。
        """
        for series in self.PIN_SERIES:
            self.pin_diff[series].pop(ix, None)
            self.pin_raw[series].pop(ix, None)
        bar = self._manager.get_bar(ix)
        window = self._bar_window(ix)
        if bar is None or window is None or not self._pin_strikes:
            return
        lo, end = window

        def iv_of(cp: str, strike: int) -> float | None:
            symbol: str = self._pin_vt_symbol(bar.vt_symbol, cp, strike)
            if live:
                value = self._live_iv(symbol)
                if value:
                    return value
            return self._pin_db_iv(symbol, lo, end)

        for series, strike in self._pin_strikes.items():
            values = [v for v in (iv_of(cp, strike) for cp in self.PIN_SERIES[series]) if v]
            if values:
                self.pin_raw[series][ix] = sum(values) / len(values)

        pins = self._pin_strikes
        p_prev, c_prev, a_prev = self.get_prev_day_option_iv(
            bar.vt_symbol, OptionPrevIvType.SAME_STRIKE,
            pins.get("put", 0), pins.get("call", 0), pins.get("atm", 0), ref_dt,
        )
        p2_prev, c2_prev, _ = self.get_prev_day_option_iv(
            bar.vt_symbol, OptionPrevIvType.SAME_STRIKE,
            pins.get("p2", 0), pins.get("c2", 0), pins.get("atm", 0), ref_dt,
        )
        for series, prev in (
            ("atm", a_prev), ("put", p_prev), ("call", c_prev),
            ("p2", p2_prev), ("c2", c2_prev),
        ):
            value = self.pin_raw[series].get(ix)
            if value and prev:
                self.pin_diff[series][ix] = value - prev * 100.0

    def _is_live_bar(self, ix: int) -> bool:
        """形成中の最新の足か（立会中で、足の終わりがまだ来ていない）。"""
        if ix != self._manager.get_count() - 1:
            return False
        window = self._bar_window(ix)
        now: datetime = datetime.now(DB_TZ)
        return window is not None and window[1] > now and jpx_market_open(datetime.now())

    def _init_pinned(self, bars: list[BarData], dt: datetime) -> None:
        """行使価格を最新の足に固定し、15分足を読んで全部の足に付ける。"""
        self._clear_pinned()
        if not bars:
            return
        self._anchor_pinned(bars[-1])
        if not self._pin_strikes:
            return
        def aware(value: datetime) -> datetime:
            return value.replace(tzinfo=DB_TZ) if value.tzinfo is None else value

        self._load_pinned_iv(bars[-1].vt_symbol, aware(bars[0].datetime))
        for n, bar in enumerate(bars):
            ref_dt: datetime = dt if self.fixed_reference else bar.datetime
            self._compute_pinned(n, ref_dt, self._is_live_bar(n))

    def set_line_kinds(self, delta: bool, pinned: bool) -> None:
        """デルタ線 / ピン留め線のどちらを（両方を）出すか。"""
        if (self.show_delta_lines, self.show_pinned) == (delta, pinned):
            return
        self.show_delta_lines = delta
        turned_on: bool = pinned and not self.show_pinned
        self.show_pinned = pinned
        if turned_on and self.eris_p_iv:
            bars = self._manager.get_all_bars()
            self._init_pinned(bars, datetime.now(DB_TZ))
        self.iv_ranges.clear()
        self._invalidate()
        self.refresh_y_range()

    # 描くかどうか（系列のチェック × デルタ線のチェック）
    @property
    def draw_atm(self) -> bool:
        return self.show_atm and self.show_delta_lines

    @property
    def draw_put(self) -> bool:
        return self.show_put and self.show_delta_lines

    @property
    def draw_call(self) -> bool:
        return self.show_call and self.show_delta_lines

    @property
    def draw_d002_put(self) -> bool:
        return self.show_delta002_put and self.show_delta_lines

    @property
    def draw_d002_call(self) -> bool:
        return self.show_delta002_call and self.show_delta_lines

    def pin_specs(self) -> list[tuple[str, tuple, str]]:
        """出すピン留め線: (系列, 色, 札)。色はデルタ線と同じ。"""
        if not self.show_pinned or not self._pin_strikes:
            return []
        specs: list[tuple[str, tuple, str]] = []
        for series, color, tag, shown in (
            ("atm", WHITE_COLOR, "A固", self.show_atm),
            ("put", DOWN_COLOR, "P固", self.show_put),
            ("call", RED_COLOR, "C固", self.show_call),
            ("p2", BLUE_COLOR, "P15固", self.show_delta002_put),
            ("c2", YELLOW_COLOR, "C08固", self.show_delta002_call),
        ):
            if shown and series in self._pin_strikes:
                specs.append((series, color, tag))
        return specs

    def reload_prev_day_data(self) -> None:
        """Re-read the previous session's IVs after OptionMaster reloaded them.

        Every plotted value is 今日IV − 前日IV, computed once per bar and kept
        in the caches below (only the newest bar is ever recomputed), so the
        whole cache has to go; values are rebuilt on the next paint."""
        self.update_history(self._manager.get_all_bars())

    def update_bar(self, bar: BarData) -> None:
        """Override to clear stale zero-valued cache when new bar arrives."""
        if self._should_reinit():
            self._clear_cache()
        super().update_bar(bar)

    def update_history(self, history: list[BarData]) -> None:
        """Override to clear cache when history is reloaded."""
        self._clear_cache()
        super().update_history(history)

    def get_impv_values(self, ix: int) -> tuple[float, float, float, float, float]:
        """"""
        if ix < 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0

        # Retry init if previous attempt produced mostly zero values
        # (prev-day option data or bar eris data may not have been ready yet)
        if self._should_reinit():
            self._clear_cache()

        # When initialize, calculate all rsi value
        if not self.eris_p_iv:
            self._last_init_attempt = datetime.now(DB_TZ)
            # 日経VIの前日値は「直近セッションの1本」しか持たないので now で引く。
            # オプションIVは日足が日ごとに残っているので、各バーは自分の
            # datetime で引く（下）。now で引くと、今日の15:45が書かれた後は
            # 日中のバーまで「今日の引け」と比べてしまい、符号ごと変わる。
            dt: datetime = datetime.now(DB_TZ)
            fixed_ref = (
                self.reference_datetime(dt) if self.fixed_reference else None
            )
            bars = self._manager.get_all_bars()
            for n, bar in enumerate(bars):
                atm_price = round(bar.close_price / 1000) * 1000
                ref_dt: datetime = dt if self.fixed_reference else bar.datetime
                own_ref = self.reference_datetime(bar.datetime)
                self.own_ref_dates[n] = own_ref
                self.prev_ref_dates[n] = (
                    fixed_ref if self.fixed_reference else own_ref
                )
                prev_p_iv, prev_c_iv, prev_a_iv = self.get_prev_day_option_iv(
                    bar.vt_symbol,
                    self.prev_iv_type,
                    bar.eris_p_strike,
                    bar.eris_c_strike,
                    atm_price,
                    ref_dt
                )
                prev_d002_p_iv, prev_d002_c_iv, _ = self.get_prev_day_option_iv(
                    bar.vt_symbol,
                    self.prev_iv_type,
                    bar.delta002_p_strike,
                    bar.delta002_c_strike,
                    atm_price,
                    ref_dt
                )
                prev_n225_vi = self._prev_vi(self.prev_ref_dates[n], dt)
                prev_n225_vi_m1 = self._prev_vi(
                    self.prev_ref_dates[n], dt, "n225_vi_m1"
                )

                iv = bar.eris_p_iv
                self.eris_p_iv[n] = (iv - prev_p_iv) * 100.0 if iv is not None and iv != 0 and prev_p_iv else 0
                self.eris_p_strike[n] = bar.eris_p_strike
                self.eris_p_delta[n] = bar.eris_p_delta

                iv = bar.eris_c_iv
                self.eris_c_iv[n] = (iv - prev_c_iv) * 100.0 if iv is not None and iv != 0 and prev_c_iv else 0
                self.eris_c_strike[n] = bar.eris_c_strike
                self.eris_c_delta[n] = bar.eris_c_delta

                iv = bar.delta002_p_iv
                self.delta002_p_iv[n] = (iv - prev_d002_p_iv) * 100.0 if iv is not None and iv != 0 and prev_d002_p_iv else 0
                self.delta002_p_strike[n] = bar.delta002_p_strike
                self.delta002_p_delta[n] = bar.delta002_p_delta

                iv = bar.delta002_c_iv
                self.delta002_c_iv[n] = (iv - prev_d002_c_iv) * 100.0 if iv is not None and iv != 0 and prev_d002_c_iv else 0
                self.delta002_c_strike[n] = bar.delta002_c_strike
                self.delta002_c_delta[n] = bar.delta002_c_delta

                iv = bar.atm_iv
                self.atm_iv[n] = (iv - prev_a_iv) * 100.0 if iv is not None and iv != 0 and prev_a_iv else 0
                self.eris_a_strike[n] = atm_price

                # 面の上下: 同じモネネスで測り直した今日のIV − 前日同一行使価格IV。
                # 記録が無い（この列を持たない古いバー）の場合は 0。
                level_iv = getattr(bar, "atm_level_iv", None)
                self.atm_level_iv[n] = (level_iv - prev_a_iv) * 100.0 if level_iv and prev_a_iv else 0

                # atm_iv 年率から日率に変換
                self.atm_iv_daily[n] = iv * 100.0 / (252 ** 0.5) if iv is not None and iv != 0 else 0
                self.sigma_values[n] = self._futures_sigma(bar)
                self.sigma_plot[n] = self._futures_sigma_height(bar)

                iv = bar.n225_vi
                self.n225_vi[n] = (iv - prev_n225_vi) if iv is not None and iv != 0 and prev_n225_vi else 0

                iv = getattr(bar, "n225_vi_m1", 0)
                self.n225_vi_m1[n] = (iv - prev_n225_vi_m1) if iv and prev_n225_vi_m1 else 0

            # ピン留め線: 行使価格を最新の足に固定し、全部の足に付ける
            if self.show_pinned:
                self._init_pinned(bars, dt)

        new_bar = True if ix not in self.eris_p_iv else False
        update = False
        if self.eris_p_iv:
            update = True if ix == max(self.eris_p_iv.keys()) else False

        if new_bar or update:
            # Else calculate new value
            bar = self._manager.get_bar(ix)
            atm_price = round(bar.close_price / 1000) * 1000
            dt: datetime = datetime.now(DB_TZ)
            ref_dt: datetime = dt if self.fixed_reference else bar.datetime
            own_ref = self.reference_datetime(bar.datetime)
            self.own_ref_dates[ix] = own_ref
            self.prev_ref_dates[ix] = (
                self.reference_datetime(dt) if self.fixed_reference else own_ref
            )
            prev_p_iv, prev_c_iv, prev_a_iv = self.get_prev_day_option_iv(
                bar.vt_symbol,
                self.prev_iv_type,
                bar.eris_p_strike,
                bar.eris_c_strike,
                atm_price,
                ref_dt
            )
            prev_d002_p_iv, prev_d002_c_iv, _ = self.get_prev_day_option_iv(
                bar.vt_symbol,
                self.prev_iv_type,
                bar.delta002_p_strike,
                bar.delta002_c_strike,
                atm_price,
                ref_dt
            )
            prev_n225_vi = self._prev_vi(self.prev_ref_dates[ix], dt)
            prev_n225_vi_m1 = self._prev_vi(
                self.prev_ref_dates[ix], dt, "n225_vi_m1"
            )

            iv = bar.eris_p_iv
            self.eris_p_iv[ix] = (iv - prev_p_iv) * 100.0 if iv is not None and iv != 0 and prev_p_iv else 0
            self.eris_p_strike[ix] = bar.eris_p_strike
            self.eris_p_delta[ix] = bar.eris_p_delta

            iv = bar.eris_c_iv
            self.eris_c_iv[ix] = (iv - prev_c_iv) * 100.0 if iv is not None and iv != 0 and prev_c_iv else 0
            self.eris_c_strike[ix] = bar.eris_c_strike
            self.eris_c_delta[ix] = bar.eris_c_delta

            iv = bar.delta002_p_iv
            self.delta002_p_iv[ix] = (iv - prev_d002_p_iv) * 100.0 if iv is not None and iv != 0 and prev_d002_p_iv else 0
            self.delta002_p_strike[ix] = bar.delta002_p_strike
            self.delta002_p_delta[ix] = bar.delta002_p_delta

            iv = bar.delta002_c_iv
            self.delta002_c_iv[ix] = (iv - prev_d002_c_iv) * 100.0 if iv is not None and iv != 0 and prev_d002_c_iv else 0
            self.delta002_c_strike[ix] = bar.delta002_c_strike
            self.delta002_c_delta[ix] = bar.delta002_c_delta

            iv = bar.atm_iv
            self.atm_iv[ix] = (iv - prev_a_iv) * 100.0 if iv is not None and iv != 0 and prev_a_iv else 0
            self.eris_a_strike[ix] = atm_price

            # 面の上下: 同じモネネスで測り直した今日のIV − 前日同一行使価格IV。
            # 記録が無い（この列を持たない古いバー）の場合は 0。
            level_iv = getattr(bar, "atm_level_iv", None)
            self.atm_level_iv[ix] = (level_iv - prev_a_iv) * 100.0 if level_iv and prev_a_iv else 0

            # atm_iv 年率から日率に変換
            self.atm_iv_daily[ix] = iv * 100.0 / (252 ** 0.5) if iv is not None and iv != 0 else 0
            self.sigma_values[ix] = self._futures_sigma(bar)
            self.sigma_plot[ix] = self._futures_sigma_height(bar)

            iv = bar.n225_vi
            self.n225_vi[ix] = (iv - prev_n225_vi) if iv is not None and iv != 0 and prev_n225_vi else 0

            iv = getattr(bar, "n225_vi_m1", 0)
            self.n225_vi_m1[ix] = (iv - prev_n225_vi_m1) if iv and prev_n225_vi_m1 else 0

            # ピン留め線の最新の足: 形成中ならチェーンの今のIV（ティック更新）。
            # 行使価格は付け直さない（付け直しは履歴の読み直し／再表示で）。
            if self.show_pinned and self._pin_strikes:
                self._compute_pinned(ix, ref_dt, self._is_live_bar(ix))

        # Return if already calcualted
        if ix in self.eris_p_iv:
            return self.eris_p_iv[ix], self.eris_c_iv[ix], self.atm_iv[ix], self.atm_iv_daily[ix], self.n225_vi[ix]

        return 0.0, 0.0, 0.0, 0.0, 0.0

    def _draw_bar_picture(self, ix: int, bar: BarData) -> QtGui.QPicture:
        # Create objects
        p_iv, c_iv, atm_iv, atm_iv_daily, n225_vi = self.get_impv_values(ix)
        d002_p_iv = self.delta002_p_iv.get(ix, 0.0)
        d002_c_iv = self.delta002_c_iv.get(ix, 0.0)

        # Each series: (current value, previous-bar value, pen, brush, strike map).
        # The previous value comes from the per-index cache so we can connect
        # consecutive bars into a line. The strike map lets us detect a strike
        # "roll": when this bar's reference strike differs from the previous
        # bar's, the same-strike day-over-day diff is comparing a DIFFERENT
        # strike, so the jump is not a genuine IV move — we flag it (see below).
        series_points: list[tuple[float, float | None, QtGui.QPen, QtGui.QBrush, Dict[int, int]]] = []
        if self.draw_put:
            series_points.append(
                (p_iv, self.eris_p_iv.get(ix - 1), self.ask_pen, self.ask_brush, self.eris_p_strike)
            )
        if self.draw_call:
            series_points.append(
                (c_iv, self.eris_c_iv.get(ix - 1), self.bid_pen, self.bid_brush, self.eris_c_strike)
            )
        if self.draw_d002_put:
            series_points.append(
                (d002_p_iv, self.delta002_p_iv.get(ix - 1), self.delta002_p_pen, self.delta002_p_brush, self.delta002_p_strike)
            )
        if self.draw_d002_call:
            series_points.append(
                (d002_c_iv, self.delta002_c_iv.get(ix - 1), self.delta002_c_pen, self.delta002_c_brush, self.delta002_c_strike)
            )
        if self.draw_atm:
            series_points.append(
                (atm_iv, self.atm_iv.get(ix - 1), self.atm_pen, self.atm_brush, self.eris_a_strike)
            )
        if self.show_atm_level:
            series_points.append(
                (self.atm_level_iv.get(ix, 0.0), self.atm_level_iv.get(ix - 1),
                 self.atm_level_pen, self.atm_level_brush, self.eris_a_strike)
            )
        if self.show_sigma:
            # σは行使価格に紐づかないので、行使価格変更の破線は付けない
            series_points.append(
                (self.sigma_plot.get(ix, 0.0), self.sigma_plot.get(ix - 1),
                 self.sigma_pen, self.sigma_brush, {})
            )
        if self.show_vi:
            series_points.append(
                (self.n225_vi.get(ix, 0.0), self.n225_vi.get(ix - 1),
                 self.vi_pen, self.vi_brush, {})
            )
        if self.show_vi_m1:
            series_points.append(
                (self.n225_vi_m1.get(ix, 0.0), self.n225_vi_m1.get(ix - 1),
                 self.vi_m1_pen, self.vi_m1_brush, {})
            )

        picture = QtGui.QPicture()
        painter = QtGui.QPainter(picture)

        # その足がくらべている引けが1本前と変わった位置＝毎日17:00の足。
        # 基準固定がOFFならそこでバーが0から描き直され、ONでも「どこからが
        # その日のぶんか」の目印になるので、どちらでも同じ位置に引く。
        own_reference = self.own_ref_dates.get(ix)
        previous_own = self.own_ref_dates.get(ix - 1)
        if own_reference and previous_own and own_reference != previous_own:
            painter.setPen(self.session_pen)
            painter.drawLine(
                QtCore.QPointF(ix - 0.5, -999999),
                QtCore.QPointF(ix - 0.5, 999999),
            )

        # Each series is a bar from 0 to its value, drawn the way the
        # エントリー判定 chart draws them: a translucent fill so an overlapped
        # bar still shows through, a solid outline for identity, the SHORTEST
        # bar last so it is never buried, and every outline after every fill.
        half: float = BAR_WIDTH
        bars: list[tuple[float, QtGui.QPen, bool]] = []
        for value, _prev_value, pen, _brush, strike_map in series_points:
            # Strike roll? This bar's reference strike differs from prev bar's.
            s_now = strike_map.get(ix)
            s_prev = strike_map.get(ix - 1)
            rolled: bool = (
                s_now is not None and s_prev is not None and s_now != s_prev
            )
            bars.append((value, pen, rolled))
        bars.sort(key=lambda t: abs(t[0]), reverse=True)

        if self.line_mode:
            # 線: 1本前の点からこの点へ（エントリー判定の「線」と同じ）。
            # 基準固定 OFF で基準が入れ替わった足（毎日17:00）は、前の基準の
            # 最後の点とつながない。行使価格が入れ替わった足の線は破線。
            ref_break: bool = bool(
                not self.fixed_reference and own_reference and previous_own
                and own_reference != previous_own
            )
            for value, prev_value, pen, _brush, strike_map in series_points:
                if not value:
                    continue
                if prev_value and not ref_break:
                    s_now = strike_map.get(ix)
                    s_prev = strike_map.get(ix - 1)
                    seg_pen: QtGui.QPen = QtGui.QPen(pen)
                    seg_pen.setWidthF(1.5)
                    seg_pen.setCosmetic(True)       # 太さは画面の px
                    if s_now is not None and s_prev is not None and s_now != s_prev:
                        seg_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
                    painter.setPen(seg_pen)
                    painter.drawLine(
                        QtCore.QPointF(ix - 1, prev_value),
                        QtCore.QPointF(ix, value),
                    )
                # 点の印は短い太い横棒（drawPoint は QPicture の再生時に
                # データ座標で太さが拡大されてしまうため）
                dot_pen: QtGui.QPen = QtGui.QPen(pen)
                dot_pen.setWidthF(3.0)
                dot_pen.setCosmetic(True)
                dot_pen.setStyle(QtCore.Qt.PenStyle.SolidLine)
                painter.setPen(dot_pen)
                painter.drawLine(
                    QtCore.QPointF(ix - 0.12, value),
                    QtCore.QPointF(ix + 0.12, value),
                )
            bars = []                   # 棒は描かない

        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        for value, pen, _rolled in bars:
            if not value:
                continue
            fill: QtGui.QColor = QtGui.QColor(pen.color())
            fill.setAlphaF(self.fill_alpha)
            painter.setBrush(QtGui.QBrush(fill))
            painter.drawRect(QtCore.QRectF(
                ix - half, min(0.0, value), half * 2, abs(value)
            ))

        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for value, pen, rolled in bars:
            if not value:
                continue
            edge_pen: QtGui.QPen = QtGui.QPen(pen)
            if rolled:
                # the day-over-day diff changed strike here — not a real move
                edge_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
            painter.setPen(edge_pen)
            painter.drawRect(QtCore.QRectF(
                ix - half, min(0.0, value), half * 2, abs(value)
            ))

        # ピン留め線（固定行使価格）: デルタ線と同じ色の破線＋点。棒モードでも
        # 線で描く（棒を重ねると読めないため）。銘柄は変わらないので行使価格
        # 変更の印は無い。基準固定OFFで基準が入れ替わる足では線を切る。
        pin_ref_break: bool = bool(
            not self.fixed_reference and own_reference and previous_own
            and own_reference != previous_own
        )
        for series, color, _tag in self.pin_specs():
            value = self.pin_diff[series].get(ix)
            if value is None:
                continue
            prev_value = self.pin_diff[series].get(ix - 1)
            if prev_value is not None and not pin_ref_break:
                pin_pen: QtGui.QPen = pg.mkPen(color=color)
                pin_pen.setWidthF(1.5)
                pin_pen.setCosmetic(True)
                pin_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
                painter.setPen(pin_pen)
                painter.drawLine(
                    QtCore.QPointF(ix - 1, prev_value), QtCore.QPointF(ix, value)
                )
            pin_dot: QtGui.QPen = pg.mkPen(color=color)
            pin_dot.setWidthF(2.0)
            pin_dot.setCosmetic(True)
            painter.setPen(pin_dot)
            painter.drawLine(
                QtCore.QPointF(ix - 0.12, value), QtCore.QPointF(ix + 0.12, value)
            )

        # 0の線（棒・線の上に重ねる）
        painter.setPen(self.zero_pen)
        painter.drawLine(
            QtCore.QPointF(ix - 0.5, 0),
            QtCore.QPointF(ix + 0.5, 0),
        )

        # σの段（±0.5σ … ±3.0σ）は全部引く（エントリー判定の前日比IVと
        # 同じ）。軸は ±0.5σ までしか広げないので、外の段は見えないだけ。
        # 見た目もエントリー判定と同じ: 白の破線、±0.5σ は濃く、外の段は薄く。
        # 1本前の足に ATM IV があれば境目で縦につなぎ、階段状の1本の線にする。
        if atm_iv_daily > 0:
            prev_daily: float = self.atm_iv_daily.get(ix - 1, 0.0)
            for mult in SIGMA_STEPS:
                painter.setPen(
                    self.sigma_half_pen if mult == 0.5 else self.sigma_step_pen
                )
                for sign in (1.0, -1.0):
                    draw_step_level(
                        painter, ix, sign * atm_iv_daily * mult,
                        sign * prev_daily * mult if prev_daily > 0 else None,
                    )

        # Finish
        painter.end()
        return picture

    def boundingRect(self) -> QtCore.QRectF:
        """"""
        min_iv, max_iv = self.get_iv_range()
        rect = QtCore.QRectF(
            0,
            min_iv,
            len(self._bar_picutures),
            max_iv - min_iv
        )
        return rect

    def get_y_range( self, min_ix: int = None, max_ix: int = None) -> Tuple[float, float]:

        min_iv, max_iv = self.get_iv_range(min_ix, max_ix)
        # print(f"get_y_range: {min_ix} - {max_ix} : {min_iv} - {max_iv}")
        return min_iv, max_iv

    def _fill_range(self, first: int, last: int) -> None:
        """[first, last] のバーの値を、まだ無ければ計算しておく。

        範囲を測るのは「これから描く値」に対してなので、キャッシュが
        部分的だと大きい値を取りこぼして軸が足りなくなる。
        """
        count: int = self._manager.get_count()
        if count <= 0:
            return
        last = min(last, count - 1)
        for ix in range(max(0, first), last + 1):
            if ix not in self.eris_p_iv:
                self.get_impv_values(ix)

    @staticmethod
    def _futures_sigma(bar: BarData) -> float:
        """先物が 0σ（前日の引け）から何σ離れているか。

        先物パネルのσのはしごと同じ式。基準が無い足は 0（棒が出ない）。
        """
        base: float = bar.pre_close or 0.0
        iv: float = getattr(bar, "atm_iv", 0) or 0.0
        if base <= 0 or iv <= 0:
            return 0.0
        return (bar.close_price - base) / (base * iv / (252 ** 0.5))

    @staticmethod
    def _futures_sigma_height(bar: BarData) -> float:
        """先物σを前日比IVのパネルに描く高さ（σ × IVの1σ）。

        σ × ATM IV(%) / √252 を約分すると先物の前日比(%)になる。σ帯と同じ
        物差しなので、先物 +1.0σ は IV の +1.0σ帯の上に乗る。基準が無い足は 0。
        """
        base: float = bar.pre_close or 0.0
        iv: float = getattr(bar, "atm_iv", 0) or 0.0
        if base <= 0 or iv <= 0:
            return 0.0
        return (bar.close_price - base) / base * 100.0

    def _values_in(self, data: Dict[int, float], first: int, last: int) -> list[float]:
        """[first, last] のバーの値。位置ではなくキーで引く。

        辞書は普通 0..N の順に入るが、一部だけ作り直されると歯抜けや
        並びのずれが起こり得る。位置でスライスすると別のバーを読んでしまう
        （開始が負だと末尾から数えて空になる）ので、キーで引く。
        """
        return [value for ix in range(first, last + 1)
                if (value := data.get(ix)) is not None]

    def _drawn_value_bounds(self, first: int, last: int) -> tuple[float, float] | None:
        """いま描いている系列の、その範囲での最小・最大。

        表示中の系列だけを見るので、「棒は出ているのに軸に入っていない」
        という状態をそのまま検出できる。
        """
        series: list[tuple[Dict[int, float], bool]] = [
            (self.eris_p_iv, self.draw_put),
            (self.eris_c_iv, self.draw_call),
            (self.atm_iv, self.draw_atm),
            (self.atm_level_iv, self.show_atm_level),
            (self.sigma_plot, self.show_sigma),
            (self.n225_vi, self.show_vi),
            (self.n225_vi_m1, self.show_vi_m1),
            (self.delta002_p_iv, self.draw_d002_put),
            (self.delta002_c_iv, self.draw_d002_call),
        ] + [(self.pin_diff[s], True) for s, _c, _t in self.pin_specs()]
        self._fill_range(first, last)
        values: list[float] = []
        for data, shown in series:
            if shown:
                values += self._values_in(data, first, last)
        if not values:
            return None
        return min(values), max(values)

    def get_iv_range(self, min_ix: float | None = None, max_ix: float | None = None) -> tuple[float, float]:
        """
        Get iv range to show within given index range.
        """
        if not self.eris_p_iv and self._manager.get_count() > 0:
            self.get_impv_values(0)

        if not self.eris_p_iv:
            return -3.0, 3.0

        # 値はキーで引くので、窓は「最大の添字」で切る。件数（len）で切ると、
        # 窓のぶんだけ計算した歯抜け状態で添字より小さくなり、窓が消えて
        # 既定値（±3）に落ちてしまう。
        last_ix: int = max(self.eris_p_iv)
        if min_ix is None or max_ix is None:
            min_ix = 0
            max_ix = last_ix
        else:
            min_ix = max(0, to_int(min_ix))
            max_ix = min(to_int(max_ix), last_ix)

        if min_ix > max_ix:
            return -3.0, 3.0

        buf: tuple[float, float] | None = self.iv_ranges.get((min_ix, max_ix), None)
        if buf:
            return buf

        # 測る前に窓のぶんを揃える。ここが歯抜けだと、描かれる大きい値を
        # 数え落として軸が足りなくなる。
        self._fill_range(min_ix, max_ix)

        p_iv_values = self._values_in(self.eris_p_iv, min_ix, max_ix) or [0.0]
        p_iv_min = min(p_iv_values)
        p_iv_max = max(p_iv_values)

        c_iv_values = self._values_in(self.eris_c_iv, min_ix, max_ix) or [0.0]
        c_iv_min = min(c_iv_values)
        c_iv_max = max(c_iv_values)

        d002_p_values = self._values_in(self.delta002_p_iv, min_ix, max_ix) or [0.0]
        d002_p_min = min(d002_p_values)
        d002_p_max = max(d002_p_values)

        d002_c_values = self._values_in(self.delta002_c_iv, min_ix, max_ix) or [0.0]
        d002_c_min = min(d002_c_values)
        d002_c_max = max(d002_c_values)


        atm_iv_values = self._values_in(self.atm_iv, min_ix, max_ix) or [0.0]
        atm_iv_min = min(atm_iv_values)
        atm_iv_max = max(atm_iv_values)

        # n225_vi_values = list(self.n225_vi.values())[min_ix:max_ix + 1]
        # n225_vi_min = min(n225_vi_values)
        # n225_vi_max = max(n225_vi_values)

        atm_iv_daily_values = self._values_in(self.atm_iv_daily, min_ix, max_ix) or [0.0]
        atm_iv_daily_max = max(atm_iv_daily_values) * 0.5 # atm_iv_daily upper line
        atm_iv_daily_min = -atm_iv_daily_max        # atm_iv_daily lower line

        level_values = self._values_in(self.atm_level_iv, min_ix, max_ix) or [0.0]
        sigma_vals = self._values_in(self.sigma_plot, min_ix, max_ix) or [0.0]

        # σバンド（atm_iv_daily）はATMの表示に関係なく引くので常に入れるが、
        # ATMの棒自体は非表示なら軸を決めない（見えていない系列で軸が広がると、
        # 表示中の棒が潰れてしまう）。
        min_candidates: list[float] = [atm_iv_daily_min]
        max_candidates: list[float] = [atm_iv_daily_max]
        if self.draw_put:
            min_candidates.append(p_iv_min)
            max_candidates.append(p_iv_max)
        if self.draw_call:
            min_candidates.append(c_iv_min)
            max_candidates.append(c_iv_max)
        for series, _color, _tag in self.pin_specs():
            pin_values = self._values_in(self.pin_diff[series], min_ix, max_ix)
            if pin_values:
                min_candidates.append(min(pin_values))
                max_candidates.append(max(pin_values))
        if self.draw_atm:
            min_candidates.append(atm_iv_min)
            max_candidates.append(atm_iv_max)
        if self.show_atm_level:
            min_candidates.append(min(level_values))
            max_candidates.append(max(level_values))
        if self.show_sigma:
            min_candidates.append(min(sigma_vals))
            max_candidates.append(max(sigma_vals))
        if self.show_vi:
            vi_vals = self._values_in(self.n225_vi, min_ix, max_ix) or [0.0]
            min_candidates.append(min(vi_vals))
            max_candidates.append(max(vi_vals))
        if self.show_vi_m1:
            vi_m1_vals = self._values_in(self.n225_vi_m1, min_ix, max_ix) or [0.0]
            min_candidates.append(min(vi_m1_vals))
            max_candidates.append(max(vi_m1_vals))
        if self.draw_d002_put:
            min_candidates.append(d002_p_min)
            max_candidates.append(d002_p_max)
        if self.draw_d002_call:
            min_candidates.append(d002_c_min)
            max_candidates.append(d002_c_max)
        min_iv = min(min_candidates)
        max_iv = max(max_candidates)

        # Add headroom so an extreme latest point (and its value label, which
        # sits at that point's height) isn't clipped at the top/bottom edge.
        span: float = max_iv - min_iv
        pad: float = span * 0.08 if span > 0 else 0.1
        min_iv -= pad
        max_iv += pad

        self.iv_ranges[(min_ix, max_ix)] = (min_iv, max_iv)
        return min_iv, max_iv

    @property
    def show_delta002(self) -> bool:
        """Δ0.15P/0.08C のどちらかが出ているか（軸やラベルのまとめ判定用）。"""
        return self.show_delta002_put or self.show_delta002_call

    def set_show_delta002(self, put: bool, call: bool | None = None) -> None:
        """Toggle the d002 series; clear caches so bars and y-range recompute."""
        if call is None:            # 旧来の1引数呼び出し（両方まとめて）
            call = put
        if (self.show_delta002_put, self.show_delta002_call) == (put, call):
            return
        self.show_delta002_put = put
        self.show_delta002_call = call
        self.iv_ranges.clear()
        self.refresh_y_range()
        # Invalidate cached bar pictures WITHOUT dropping the keys: the base
        # paint loop indexes _bar_picutures[ix] and bounds max_ix by its len,
        # so clearing the dict would blank the whole item.
        self._bar_picutures = {ix: None for ix in self._bar_picutures}
        self._item_picuture = None
        self.update()

    def set_show_entry_signal(self, show: bool) -> None:
        """Toggle the ▲ IV-expansion entry labels."""
        if self.show_entry_signal == show:
            return
        self.show_entry_signal = show
        self.update()

    def _invalidate(self) -> None:
        """Force every bar picture to be re-drawn on the next paint."""
        # The paint loop indexes _bar_picutures[ix] and bounds max_ix by its
        # len, so the keys must stay — only the pictures are dropped.
        self._bar_picutures = {ix: None for ix in self._bar_picutures}
        self._item_picuture = None
        # boundingRect は IV の範囲から作っているので、値が変わったことを
        # Qt に伝えないと古い矩形のまま（＝はみ出した分が描かれない）。
        self.prepareGeometryChange()
        self.update()

    def set_fill_alpha(self, alpha: float) -> None:
        """Opacity of the bar fills (the outlines stay solid)."""
        if abs(self.fill_alpha - alpha) < 1e-6:
            return
        self.fill_alpha = alpha
        self._invalidate()

    def set_series_visible(
        self, atm: bool, put: bool, call: bool, level: bool = True,
        sigma: bool = False, vi: bool = True, vi_m1: bool = True
    ) -> None:
        """Show/hide the ATM, Δ0.1 Put, Δ0.1 Call, ATM面の上下, 先物σ,
        日経VI and VI 1限月."""
        state = (atm, put, call, level, sigma, vi, vi_m1)
        if state == (self.show_atm, self.show_put, self.show_call,
                     self.show_atm_level, self.show_sigma, self.show_vi,
                     self.show_vi_m1):
            return
        (
            self.show_atm, self.show_put, self.show_call,
            self.show_atm_level, self.show_sigma, self.show_vi,
            self.show_vi_m1
        ) = state
        self.iv_ranges.clear()      # 面の上下 takes part in the y-range
        self._invalidate()
        self.refresh_y_range()

    def set_line_mode(self, line: bool) -> None:
        """前日比IVを線で描くか（True）、棒で描くか（False）。"""
        if self.line_mode == line:
            return
        self.line_mode = line
        self._invalidate()

    def set_fixed_reference(self, fixed: bool) -> None:
        """基準日を全バー共通の1本にするか、各足の前日にするか。"""
        if self.fixed_reference == fixed:
            return
        self.fixed_reference = fixed
        self._clear_cache()
        self._invalidate()
        self.refresh_y_range()

    def reference_datetime(self, dt: "datetime | None" = None) -> "datetime | None":
        """`dt` の足が 0 の基準にしている日足スナップショットの時刻。

        省略時は現在時刻。基準固定のときは全足これになる。
        """
        main_engine = self._manager.main_engine
        option_engine = main_engine.get_engine(OPTION_APP_NAME)
        if not option_engine:
            return None
        return option_engine.prev_day_option.get_prev_day_datetime(
            dt or datetime.now(DB_TZ), self.prev_days_back
        )

    def set_show_strike_roll(self, show: bool) -> None:
        """Toggle the strike-roll (prev|now) labels."""
        if self.show_strike_roll == show:
            return
        self.show_strike_roll = show
        self.update()

    def _apply_y_range(self, view_box, low: float, high: float) -> None:
        """Y範囲を当てる。描画の外で、上下限を広げてから。

        ChartWidget が update_history のときに入れたY方向の上下限は、値が
        総入れ替えになっても古いまま残る。pyqtgraph はその上下限で
        setYRange を切り詰めるので、先に今の全データぶんまで広げておく。
        """
        self._pending_y_range = True

        def apply() -> None:
            self._pending_y_range = False
            full_low, full_high = self.get_iv_range()
            view_box.setLimits(
                yMin=min(full_low, low), yMax=max(full_high, high)
            )
            view_box.setYRange(low, high, padding=0)

        QtCore.QTimer.singleShot(0, apply)

    def refresh_y_range(self) -> None:
        """今の値に合わせてY範囲を引き直す（広げるだけでなく縮めもする）。

        設定を変えると全バーの値が入れ替わるので、はみ出し判定ではなく
        無条件に合わせる。Qt はペイント中のビュー変更を受け付けないことが
        あるため、適用はイベントループに逃がす。
        """
        view_box = self.getViewBox()
        if view_box is None:
            return

        (x_min, x_max), _ = view_box.viewRange()
        first: int = max(0, int(x_min))
        last: int = int(x_max)

        low, high = self.get_iv_range(first, last)
        bounds = self._drawn_value_bounds(first, last)
        if bounds is not None:
            low = min(low, bounds[0])
            high = max(high, bounds[1])
        span: float = high - low
        pad: float = span * 0.08 if span > 0 else 0.1
        low -= pad
        high += pad
        self._apply_y_range(view_box, low, high)

    def _ensure_y_range(self) -> None:
        """今描いている値がY軸に収まっていなければ、その場で範囲を直す。

        基準固定の切替などで全バーの値が一気に変わったとき、範囲の更新が
        取りこぼされると棒が切れたままになる。収まっていれば何もしないので、
        普段の描画には効かない（収まった次の描画で呼ばれても何もしない）。
        """
        view_box = self.getViewBox()
        if view_box is None or not self.eris_p_iv:
            return

        (x_min, x_max), (y_min, y_max) = view_box.viewRange()
        # ビューの左端は余白の分だけ負になる（-1.0 など）
        first: int = max(0, int(x_min))
        last: int = int(x_max)

        # 判断は「実際に描いた値」で行う。範囲の計算（get_iv_range）と
        # 描画がどこかで食い違っていても、棒が切れたままにはならない。
        bounds = self._drawn_value_bounds(first, last)
        if bounds is None:
            return
        drawn_low, drawn_high = bounds
        margin: float = max(abs(drawn_high - drawn_low), 1.0) * 0.01
        if drawn_low >= y_min - margin and drawn_high <= y_max + margin:
            return

        low, high = self.get_iv_range(first, last)
        # 範囲の計算が描いた値を覆えていない場合も、そのまま合わせる。
        low = min(low, drawn_low)
        high = max(high, drawn_high)
        span: float = high - low
        pad: float = span * 0.08 if span > 0 else 0.1
        # ペイント中にビューの範囲を変えても Qt に受け付けてもらえないこと
        # があるので、描画が終わってから適用する。予約は1つだけ持つ。
        if self._pending_y_range:
            return
        self._apply_y_range(view_box, low - pad, high + pad)

    def paint(self, painter, opt, w) -> None:
        """Draw the item, then (re)position the latest-point value labels."""
        super().paint(painter, opt, w)
        self._ensure_y_range()
        self._update_value_labels()
        self._update_now_sigma_label()
        self._update_roll_labels()
        self._update_sigma_labels()
        self._update_extreme_labels()
        self._update_entry_labels()

    @staticmethod
    def _session_key(dt: datetime) -> tuple:
        """Identify which trading session a bar belongs to, using the same
        16:00 (night) / 08:00 (day) boundaries as the session lines.

          16:00–23:59  → that date's night session
          00:00–07:59  → the PREVIOUS date's night session
          08:00–15:59  → that date's day session
        """
        t = dt.time()
        if t >= time(16, 0):
            return (dt.date(), "N")
        if t < time(8, 0):
            return ((dt - timedelta(days=1)).date(), "N")
        return (dt.date(), "D")

    def _last_two_session_ix(self) -> list[int]:
        """Return the bar indices belonging to the current + previous session
        (scanning back from the latest bar; stops before the 3rd session)."""
        count: int = self._manager.get_count()
        if count == 0:
            return []
        result: list[int] = []
        distinct: list[tuple] = []
        for ix in range(count - 1, -1, -1):
            bar = self._manager.get_bar(ix)
            if bar is None:
                continue
            key = self._session_key(bar.datetime)
            if distinct and distinct[-1] == key:
                result.append(ix)
                continue
            if len(distinct) == 2:      # a 3rd session → stop
                break
            distinct.append(key)
            result.append(ix)
        result.reverse()
        return result

    def _update_extreme_labels(self) -> None:
        """Label the outermost of the three series on each visible bar.

        Three numbers on overlapping bars is unreadable, and the extreme one is
        what gets read anyway — so each bar shows at most two: the highest
        positive and the lowest negative, each in its own series colour. The
        labels thin out as the bars get narrower and disappear entirely once
        there is no room for a number.
        """
        vb = self.getViewBox()
        if vb is None or not self.eris_p_iv:
            for lbl in self._extreme_labels:
                lbl.hide()
            return

        (x0, x1), _ = vb.viewRange()
        first: int = max(0, int(x0))
        last: int = min(self._manager.get_count() - 1, int(x1) + 1)
        visible: int = last - first + 1
        if visible <= 0 or visible > 240:
            for lbl in self._extreme_labels:
                lbl.hide()
            return

        step: int = max(1, math.ceil(visible / 40))

        specs: list[tuple[Dict[int, float], tuple, bool]] = [
            (self.atm_iv, WHITE_COLOR, self.draw_atm),
            (self.atm_level_iv, SPRING_GREEN_COLOR, self.show_atm_level),
            (self.sigma_plot, YELLOW_COLOR, self.show_sigma),
            (self.n225_vi, VI_COLOR, self.show_vi),
            (self.n225_vi_m1, VI_M1_COLOR, self.show_vi_m1),
            (self.eris_p_iv, DOWN_COLOR, self.draw_put),
            (self.eris_c_iv, RED_COLOR, self.draw_call),
        ] + [
            (self.pin_diff[series], color, True)
            for series, color, _tag in self.pin_specs()
        ]

        # (足, 高さ, 数字, 色)。先物σだけ高さ（sigma_plot）と数字（σ）が違う。
        entries: list[tuple[int, float, float, tuple]] = []
        for ix in range(first, last + 1, step):
            vals = [
                (value_map[ix],
                 self.sigma_values.get(ix, 0.0)
                 if value_map is self.sigma_plot else value_map[ix],
                 color)
                for value_map, color, shown in specs
                if shown and ix in value_map and value_map[ix]
            ]
            if not vals:
                continue
            pos = [t for t in vals if t[0] > 0]
            neg = [t for t in vals if t[0] < 0]
            if pos:
                v, shown_v, color = max(pos, key=lambda t: t[0])
                entries.append((ix, v, shown_v, color))
            if neg:
                v, shown_v, color = min(neg, key=lambda t: t[0])
                entries.append((ix, v, shown_v, color))

        while len(self._extreme_labels) < len(entries):
            lbl = pg.TextItem(anchor=(0.5, 1.0))
            lbl.setFont(QtGui.QFont("Arial", 8))
            vb.addItem(lbl, ignoreBounds=True)
            self._extreme_labels.append(lbl)

        for i, lbl in enumerate(self._extreme_labels):
            if i >= len(entries):
                lbl.hide()
                continue
            ix, value, shown_value, color = entries[i]
            # above a positive bar, below a negative one
            lbl.setAnchor((0.5, 1.0) if value > 0 else (0.5, 0.0))
            lbl.setColor(color)
            lbl.setText(f"{shown_value:+.2f}")
            lbl.setPos(ix, value)
            lbl.show()

    def _roll_adjusted(
        self, window: list[int]
    ) -> tuple[Dict[int, float], Dict[int, float]]:
        """Put/Call IV with 行使価格変更 steps removed.

        eris_p_iv follows whichever strike is currently Δ0.1, so every roll
        steps the series by the skew difference between the two strikes (±1.0
        to 1.9 IV pts on nk-2610 — bigger than almost any genuine 10-minute
        move). Back-adjust it the way a rolled futures contract is
        back-adjusted: absorb the roll bar's jump into an offset so the slope
        stays comparable. Returns {ix: adjusted value} for put and call.
        """
        p_adj: Dict[int, float] = {}
        c_adj: Dict[int, float] = {}
        off_p: float = 0.0
        off_c: float = 0.0
        prev_ix: int | None = None

        for ix in window:
            if ix not in self.eris_p_iv or ix not in self.eris_c_iv:
                continue
            if prev_ix is not None:
                if self.eris_p_strike.get(ix) != self.eris_p_strike.get(prev_ix):
                    off_p += self.eris_p_iv[ix] - self.eris_p_iv[prev_ix]
                if self.eris_c_strike.get(ix) != self.eris_c_strike.get(prev_ix):
                    off_c += self.eris_c_iv[ix] - self.eris_c_iv[prev_ix]
            p_adj[ix] = self.eris_p_iv[ix] - off_p
            c_adj[ix] = self.eris_c_iv[ix] - off_c
            prev_ix = ix

        return p_adj, c_adj

    def _bar_minutes(self, window: list[int]) -> float:
        """Minutes per bar, from the bars themselves (the item is used on 1m,
        3m, 10m … charts and the lookback is defined in time, not bars)."""
        gaps: list[float] = []
        for a, b in zip(window, window[1:]):
            bar_a = self._manager.get_bar(a)
            bar_b = self._manager.get_bar(b)
            if bar_a is None or bar_b is None:
                continue
            gap = (bar_b.datetime - bar_a.datetime).total_seconds() / 60.0
            if 0 < gap <= 240:
                gaps.append(gap)
        if not gaps:
            return 0.0
        gaps.sort()
        return gaps[len(gaps) // 2]

    def _update_entry_labels(self) -> None:
        """Mark bars where IV is *really* expanding, not faking it.

        All of these must hold, measured over SIGNAL_LOOKBACK_MINUTES:

          ATM IV          up by SIGNAL_ATM_RISE      (the anchor: its strike is
                                                      stable, so no roll noise)
          both wings      up by SIGNAL_WING_RISE     (roll-adjusted; breadth is
                                                      what separates a vol bid
                                                      from a skew move)
          held            SIGNAL_HOLD_BARS bars      (enter on the hold, not on
                                                      the spike)
          clean bar       no 行使価格変更 on the signal bar, volume above the
                          floor, and not inside the first
                          SIGNAL_OPEN_SKIP_MINUTES of a session (the reopen
                          reprices on a thin book — that is the 2026-09-11
                          17:20 trap)

        The label sits on the ATM (white) point and reads ▲ plus the ATM IV
        change over the lookback.
        """
        vb = self.getViewBox()
        window: list[int] = self._last_two_session_ix() if self.eris_p_iv else []
        if vb is None or not self.show_entry_signal or len(window) < 3:
            for lbl in self._entry_labels:
                lbl.hide()
            return

        bar_minutes: float = self._bar_minutes(window)
        if bar_minutes <= 0:
            for lbl in self._entry_labels:
                lbl.hide()
            return

        lookback: int = max(1, round(self.SIGNAL_LOOKBACK_MINUTES / bar_minutes))
        open_skip: int = max(1, round(self.SIGNAL_OPEN_SKIP_MINUTES / bar_minutes))
        min_volume: float = self.SIGNAL_VOLUME_PER_10MIN * bar_minutes / 10.0

        p_adj, c_adj = self._roll_adjusted(window)

        # How many bars into its session each bar is (for the open filter).
        session_pos: Dict[int, int] = {}
        counts: Dict[tuple, int] = {}
        for ix in window:
            bar = self._manager.get_bar(ix)
            if bar is None:
                continue
            key = self._session_key(bar.datetime)
            counts[key] = counts.get(key, 0) + 1
            session_pos[ix] = counts[key]

        entries: list[tuple[int, float, str]] = []
        run: int = 0
        armed: bool = True      # one label per run, not one per bar

        for i, ix in enumerate(window):
            back = i - lookback
            if back < 0 or ix not in p_adj or ix not in self.atm_iv:
                continue
            base_ix = window[back]
            if base_ix not in p_adj or base_ix not in self.atm_iv:
                continue

            d_atm: float = self.atm_iv[ix] - self.atm_iv[base_ix]
            d_put: float = p_adj[ix] - p_adj[base_ix]
            d_call: float = c_adj[ix] - c_adj[base_ix]

            trend_ok: bool = (
                d_atm >= self.SIGNAL_ATM_RISE
                and d_put >= self.SIGNAL_WING_RISE
                and d_call >= self.SIGNAL_WING_RISE
            )
            if not trend_ok:
                run = 0
                armed = True
                continue
            run += 1
            if run < self.SIGNAL_HOLD_BARS or not armed:
                continue

            # The signal bar itself must be trustworthy.
            prev_ix = window[i - 1]
            if (self.eris_p_strike.get(ix) != self.eris_p_strike.get(prev_ix)
                    or self.eris_c_strike.get(ix) != self.eris_c_strike.get(prev_ix)):
                continue

            bar = self._manager.get_bar(ix)
            if bar is None or bar.volume < min_volume:
                continue
            if session_pos.get(ix, 0) <= open_skip:
                continue
            if self.SIGNAL_DAY_SESSION_ONLY and self._session_key(bar.datetime)[1] != "D":
                continue

            entries.append((ix, self.atm_iv[ix], f"▲{d_atm:+.1f}"))
            armed = False

        while len(self._entry_labels) < len(entries):
            lbl = pg.TextItem(anchor=(0.5, 1.0))
            lbl.setFont(QtGui.QFont("Arial", 9))
            vb.addItem(lbl, ignoreBounds=True)
            self._entry_labels.append(lbl)

        for i, lbl in enumerate(self._entry_labels):
            if i >= len(entries):
                lbl.hide()
                continue
            ix, value, text = entries[i]
            lbl.setColor(SPRING_GREEN_COLOR)
            lbl.setText(text)
            lbl.setPos(ix, value)
            lbl.show()

    def _update_sigma_labels(self) -> None:
        """Place ±0.5σ/±1.0σ… labels next to the latest bar's ATM-IV band
        lines. Mirrors the ladder drawn in _draw_bar_picture: ±0.5σ always,
        then each higher level only on the side whose IV extreme has broken
        through. Hidden entirely when the latest bar has no ATM-IV band."""
        vb = self.getViewBox()
        if vb is None or not self.eris_p_iv:
            for lbl in self._sigma_labels:
                lbl.hide()
            return

        last_ix: int = max(self.eris_p_iv.keys())
        atm_iv_daily: float = self.atm_iv_daily.get(last_ix, 0.0)
        if atm_iv_daily <= 0:
            for lbl in self._sigma_labels:
                lbl.hide()
            return

        # (text, y-value) — 全部の段。表示範囲の外の札は下で隠す。
        entries: list[tuple[str, float]] = []
        for mult in SIGMA_STEPS:
            entries.append((f"+{mult:.1f}σ", atm_iv_daily * mult))
            entries.append((f"-{mult:.1f}σ", -atm_iv_daily * mult))

        while len(self._sigma_labels) < len(entries):
            lbl = pg.TextItem(anchor=(0.0, 0.5))
            # Explicit family: the default/empty-family font lacks the Greek
            # σ glyph and silently drops it (label showed "+0.5", not "+0.5σ").
            lbl.setFont(QtGui.QFont("Arial", 8))
            vb.addItem(lbl, ignoreBounds=True)
            self._sigma_labels.append(lbl)

        # 最後の足の右は空けない（足をY軸に寄せる）ので、線の左端に置く
        # （エントリー判定と同じ）。右の目盛りは現在値の札が使う。
        (x_left, _x_right), (y_low, y_high) = vb.viewRange()
        for i, lbl in enumerate(self._sigma_labels):
            if i >= len(entries):
                lbl.hide()
                continue
            text, y = entries[i]
            if not (y_low <= y <= y_high):
                lbl.hide()
                continue
            lbl.setColor(WHITE_COLOR)
            lbl.setText(text)
            lbl.setPos(x_left + 0.3, y)
            lbl.show()

    def _update_roll_labels(self) -> None:
        """Annotate visible strike-roll bars with a "prev|now" strike label."""
        vb = self.getViewBox()
        if vb is None or not self.show_strike_roll or not self.eris_p_iv:
            for lbl in self._roll_labels:
                lbl.hide()
            return

        # Only label roll bars currently in view (keeps the item count bounded).
        (x0, x1), _ = vb.viewRange()
        last_ix: int = max(self.eris_p_iv.keys())
        min_ix: int = max(1, int(x0))
        max_ix: int = min(last_ix, int(x1) + 1)

        # (value map, strike map, colour) per drawn series — a hidden series
        # must not leave a label pointing at a bar that is not there.
        specs: list[tuple[Dict[int, float], Dict[int, int], tuple]] = []
        if self.draw_put:
            specs.append((self.eris_p_iv, self.eris_p_strike, DOWN_COLOR))
        if self.draw_call:
            specs.append((self.eris_c_iv, self.eris_c_strike, RED_COLOR))
        if self.draw_atm:
            specs.append((self.atm_iv, self.eris_a_strike, WHITE_COLOR))
        if self.draw_d002_put:
            specs.append((self.delta002_p_iv, self.delta002_p_strike, BLUE_COLOR))
        if self.draw_d002_call:
            specs.append((self.delta002_c_iv, self.delta002_c_strike, YELLOW_COLOR))

        # Collect (ix, value, colour, prev_strike, now_strike) for roll bars.
        entries: list[tuple[int, float, tuple, int, int]] = []
        for value_map, strike_map, color in specs:
            for ix in range(min_ix, max_ix + 1):
                s_now = strike_map.get(ix)
                s_prev = strike_map.get(ix - 1)
                if s_now is None or s_prev is None or s_now == s_prev:
                    continue
                val = value_map.get(ix)
                if val is None:
                    continue
                entries.append((ix, val, color, int(s_prev), int(s_now)))

        # Grow the pool as needed, then set / hide each label.
        while len(self._roll_labels) < len(entries):
            lbl = pg.TextItem(anchor=(0.5, 1.0))
            lbl.setFont(QtGui.QFont("", 7))
            vb.addItem(lbl, ignoreBounds=True)
            self._roll_labels.append(lbl)

        for i, lbl in enumerate(self._roll_labels):
            if i < len(entries):
                ix, val, color, s_prev, s_now = entries[i]
                lbl.setColor(color)
                # Strikes are in units of 1000 → show 55000|56000 as 55|56
                # ("g" keeps a half-strike like 55500 as 55.5).
                lbl.setText(f"{s_prev / 1000:g}|{s_now / 1000:g}")
                # Bars are filled now, so a label placed just above a negative
                # value would sit inside the bar — put it under that one.
                lbl.setAnchor((0.5, 1.0) if val >= 0 else (0.5, 0.0))
                lbl.setPos(ix, val)
                lbl.show()
            else:
                lbl.hide()

    def _update_value_labels(self) -> None:
        """Show each series' latest value as a text label beside its last point."""
        vb = self.getViewBox()
        if vb is None or not self.eris_p_iv:
            return

        last_ix: int = max(self.eris_p_iv.keys())
        # (key, data dict, colour, short tag, visible)
        specs: list[tuple[str, Dict[int, float], tuple, str, bool]] = [
            ("eris_p", self.eris_p_iv, DOWN_COLOR, "P", self.draw_put),
            ("eris_c", self.eris_c_iv, RED_COLOR, "C", self.draw_call),
            ("atm", self.atm_iv, WHITE_COLOR, "A", self.draw_atm),
            ("atm_level", self.atm_level_iv, SPRING_GREEN_COLOR, "面", self.show_atm_level),
            ("d002_p", self.delta002_p_iv, BLUE_COLOR, "P15", self.draw_d002_put),
            ("d002_c", self.delta002_c_iv, YELLOW_COLOR, "C08", self.draw_d002_call),
            ("vi", self.n225_vi, VI_COLOR, "VI", self.show_vi),
            ("vi_m1", self.n225_vi_m1, VI_M1_COLOR, "VI1", self.show_vi_m1),
        ]
        # ピン留め線の札（「固」付き）。出していない系列の札は隠す。
        shown_pins: set[str] = {s for s, _c, _t in self.pin_specs()}
        for series, color, tag in (
            ("atm", WHITE_COLOR, "A固"), ("put", DOWN_COLOR, "P固"),
            ("call", RED_COLOR, "C固"), ("p2", BLUE_COLOR, "P15固"),
            ("c2", YELLOW_COLOR, "C08固"),
        ):
            specs.append((
                "pin_" + series, self.pin_diff[series], color, tag,
                series in shown_pins,
            ))

        for key, data, color, tag, visible in specs:
            label = self._value_labels.get(key)
            value = data.get(last_ix)
            if not visible or value is None:
                if label is not None:
                    label.hide()
                continue
            if label is None:
                # 右の目盛りの上に出す札（エントリー判定と同じ）
                label = make_axis_tag(vb, color, size=9)
                label.setZValue(7)     # 先物σの札より手前
                self._value_labels[key] = label
            # 高さはその値そのもの。表示範囲の外なら端で止めて矢印を付ける。
            text: str = f"{tag}{value:+.2f}"
            pos_y: float = value
            y_low, y_high = vb.viewRange()[1]
            if value > y_high:
                pos_y, text = y_high, f"↑{text}"
            elif value < y_low:
                pos_y, text = y_low, f"↓{text}"
            label.setText(text)
            place_axis_tag(label, vb, pos_y)

    def _update_now_sigma_label(self) -> None:
        """先物の現在値が 0σ（前日の引け）から何σ離れているかを右端に出す。

        中身は先物パネルのσのはしごと同じ基準なので、`+1.0σ` の線に乗れば
        `+1.00σ` になる。0σ の線と同じ黄色にして、IVの各系列と取り違えない
        ようにしてある。置き場所は他の現在値ラベルと同じ、最後の足の右。
        """
        vb = self.getViewBox()
        count: int = self._manager.get_count()
        bar = self._manager.get_bar(count - 1) if count else None
        base: float = bar.pre_close if bar and bar.pre_close > 0 else 0.0
        daily: float = (bar.atm_iv / (252 ** 0.5)) if bar and bar.atm_iv else 0.0

        if vb is None or base <= 0 or daily <= 0:
            if self._now_sigma_label is not None:
                self._now_sigma_label.hide()
            return

        sigma: float = (bar.close_price - base) / (base * daily)

        if self._now_sigma_label is None:
            # 右の目盛りの上に出す札（エントリー判定と同じ）
            label = make_axis_tag(vb, YELLOW_COLOR)
            label.setZValue(5)     # P・C の札の奥
            self._now_sigma_label = label

        # 高さは σ × IVの1σ（線と同じ sigma_plot の物差し）、数字はσ。
        # IVのσ帯の同じ段に並ぶ。軸の外に出たときは端で止めて、
        # はみ出していることを矢印で示す。
        text: str = f"{sigma:+.2f}"
        height: float = (bar.close_price - base) / base * 100.0
        pos_y: float = height
        y_low, y_high = vb.viewRange()[1]
        if height > y_high:
            pos_y, text = y_high, f"↑{text}"
        elif height < y_low:
            pos_y, text = y_low, f"↓{text}"

        label = self._now_sigma_label
        label.setText(text)
        place_axis_tag(label, vb, pos_y)

    def get_info_text(self, ix: int) -> str:
        """"""
        if ix in self.eris_p_iv:
            p_strike = self.eris_p_strike[ix]
            c_strike = self.eris_c_strike[ix]
            p_iv = self.eris_p_iv[ix]
            c_iv = self.eris_c_iv[ix]
            p_delta = self.eris_p_delta.get(ix)
            c_delta = self.eris_c_delta.get(ix)

            p_strike = int(p_strike) if p_strike is not None else "--------"
            c_strike = int(c_strike) if c_strike is not None else "--------"

            p_delta_str = f"{p_delta:.3f}" if p_delta else "----"
            c_delta_str = f"{c_delta:.3f}" if c_delta else "----"

            put      = f"P{p_delta_str}水({p_strike}) {p_iv:.2f}%"
            call     = f"C{c_delta_str}赤({c_strike}) {c_iv:.2f}%"


            d002_p_strike = self.delta002_p_strike.get(ix)
            d002_c_strike = self.delta002_c_strike.get(ix)
            d002_p_iv = self.delta002_p_iv.get(ix, 0.0)
            d002_c_iv = self.delta002_c_iv.get(ix, 0.0)
            d002_p_delta = self.delta002_p_delta.get(ix)
            d002_c_delta = self.delta002_c_delta.get(ix)

            d002_p_strike_str = int(d002_p_strike) if d002_p_strike else "--------"
            d002_c_strike_str = int(d002_c_strike) if d002_c_strike else "--------"
            d002_p_delta_str = f"{d002_p_delta:.3f}" if d002_p_delta else "----"
            d002_c_delta_str = f"{d002_c_delta:.3f}" if d002_c_delta else "----"

            put002  = f"P{d002_p_delta_str}紫({d002_p_strike_str}) {d002_p_iv:.2f}%"
            call002 = f"C{d002_c_delta_str}橙({d002_c_strike_str}) {d002_c_iv:.2f}%"

            atm_iv = self.atm_iv.get(ix, 0.0)
            atm_strike = self.eris_a_strike.get(ix)
            atm_strike_str = int(atm_strike) if atm_strike is not None else "--------"
            atm = f"ATM青({atm_strike_str}) {atm_iv:.2f}%"

            level_iv = self.atm_level_iv.get(ix, 0.0)
            level = f"面の上下緑({atm_strike_str}) {level_iv:.2f}%"

            # Δ0.15P/0.08C lines only when the toolbar checkbox is enabled.
            words: list = []
            if self.draw_d002_put:
                words.append(put002)
            if self.show_delta_lines:
                words += [put, atm, call]
            # ピン留め線: 固定した行使価格、その銘柄のIV、前日比
            for series, _color, tag in self.pin_specs():
                diff = self.pin_diff[series].get(ix)
                raw = self.pin_raw[series].get(ix)
                diff_str = f"{diff:+.2f}" if diff is not None else "---"
                raw_str = f"{raw:.2f}%" if raw is not None else "---"
                words.append(
                    f"{tag}({self._pin_strikes[series]}) {diff_str}  IV {raw_str}"
                )
            if self.show_atm_level:
                words.append(level)
            if self.show_sigma:
                words.append(f"先物σ黄 {self.sigma_values.get(ix, 0.0):+.2f}")
            if self.show_vi:
                words.append(f"日経VI紫 {self.n225_vi.get(ix, 0.0):+.2f}")
            if self.show_vi_m1:
                words.append(f"VI1限月桃 {self.n225_vi_m1.get(ix, 0.0):+.2f}")
            if self.draw_d002_call:
                words.append(call002)

            if self.fixed_reference:
                # 0がどの日かは読むうえで必須なので、カーソル情報に出す
                reference = self.reference_datetime()
                if reference is not None:
                    words.append(f"基準 {reference:%m/%d} 引け")

            text: str = "\n".join(words)
        else:
            text = "IV -"

        return text

    def clear_all(self) -> None:
        """
        Clear all data in the item.
        """
        self.eris_p_iv.clear()
        self.eris_c_iv.clear()
        self.eris_p_delta.clear()
        self.eris_c_delta.clear()
        self.delta002_p_iv.clear()
        self.delta002_c_iv.clear()
        self.delta002_p_delta.clear()
        self.delta002_c_delta.clear()
        self.atm_iv.clear()
        self.atm_level_iv.clear()
        self.sigma_values.clear()
        self.sigma_plot.clear()
        self.n225_vi.clear()
        self.n225_vi_m1.clear()
        self._prev_vi_cache.clear()
        self.prev_ref_dates.clear()
        self.own_ref_dates.clear()
        self.iv_ranges.clear()
        self._clear_pinned()
        super().clear_all()
