from copy import copy
from datetime import datetime, time, timedelta
from tzlocal import get_localzone_name

import pyqtgraph as pg

from vnpy.trader.constant import PriceType, CandleColor, OptionType, OptionPrevIvType
from vnpy.event import EventEngine, Event
from vnpy.chart import ChartWidget, CandleItem, VolumeItem
from vnpy.chart.item import ChartItem
from vnpy.chart.base import NORMAL_FONT
from vnpy.trader.engine import MainEngine
from vnpy.trader.ui import QtWidgets, QtCore
from vnpy.trader.event import EVENT_TICK
from vnpy.trader.object import ContractData, TickData, BarData, SubscribeRequest
from vnpy.trader.utility import (
    BarGenerator, ZoneInfo, save_json, load_json, jpx_market_open,
    INTERVAL_WINDOW_MAP, INTERVAL_HOUR_WINDOW_MAP,
)
from vnpy.trader.constant import Interval, Exchange
from vnpy_spreadtrading.base import SpreadItem, EVENT_SPREAD_DATA

from .rsi_item import RsiItem
from .sma_item import SmaItem
from .vqi_item import VqiItem
from .iv_item import IvItem, IvAxisItem
from .trend_item import TrendLineItem
from vnpy_optionmaster.base import (
    APP_NAME as OPTION_APP_NAME,
    EVENT_OPTION_PREV_DAY_DATA,
)

from ..engine import APP_NAME, EVENT_CHART_HISTORY, ChartWizardEngine

# Persisted manual (範囲) trend lines, keyed by vt_symbol → [[start_iso, end_iso], ...].
TRENDLINE_SETTING_FILENAME = "chartwizard_trendlines.json"
PANEL_RATIO_SETTING_FILENAME = "chartwizard_panel_ratio.json"

# 先物 : 前日比IV のパネルの高さの比（表示名, 先物の取り分）。エントリー判定の
# 「高さ」と同じ選択肢。標準は今の並び（手を加えない）。
PANEL_RATIOS: list[tuple[str, float]] = [
    ("標準", 0.0),
    ("50:50", 0.50),
    ("45:55", 0.45),
    ("40:60", 0.40),
    ("35:65", 0.35),
    ("30:70", 0.30),
]


class CustomChartWidget(ChartWidget):
    """
    Custom ChartWidget that holds a reference to main_engine.
    """
    def __init__(self, main_engine: MainEngine) -> None:
        super().__init__()
        self._manager.main_engine = main_engine
        self.secondary_items: dict[str, tuple[ChartItem, pg.ViewBox]] = {}

    def add_secondary_item(
        self,
        item_class: type[ChartItem],
        item_name: str,
        plot_name: str
    ) -> None:
        plot: pg.PlotItem = self.get_plot(plot_name)
        if not plot:
            return

        # Create and link view
        view = pg.ViewBox()
        
        # Add view to plot scene
        plot.scene().addItem(view)

        # Link view to left axis
        plot.showAxis('left')
        plot.getAxis('left').linkToView(view)

        # Link x-axis
        view.setXLink(plot)

        # Create item
        item = item_class(self._manager)
        self._items[item_name] = item      # So it gets updates
        view.addItem(item)
        self.secondary_items[item_name] = (item, view)
        self._item_plot_map2[item] = plot  # For y-range update



        # Handle resize
        def update_view_geometry() -> None:
            view.setGeometry(plot.getViewBox().sceneBoundingRect())

        plot.getViewBox().sigResized.connect(update_view_geometry)
        update_view_geometry()  # Initial call

    def _update_y_range(self) -> None:
        """
        Update the y-axis range of plots.
        """
        super()._update_y_range()  # Do the original stuff

        if not self._first_plot:
            return

        view: pg.ViewBox = self._first_plot.getViewBox()
        view_range: list = view.viewRange()

        min_ix: int = max(0, int(view_range[0][0]))
        max_ix: int = min(self._manager.get_count(), int(view_range[0][1]))

        for item, view in self.secondary_items.values():
            y_range: tuple = item.get_y_range(min_ix, max_ix)
            view.setRange(yRange=y_range, padding=0.05)

    # Right-side margin (in bars). The latest-value / σ labels sit on the
    # right axis now, so the last bar can sit right next to it (エントリー判定
    # と同じ). 0 still leaves half a bar slot after the last candle.
    RIGHT_MARGIN_BARS: int = 0

    def move_to_right(self) -> None:
        """Snap to the right but leave a small fixed margin for the labels."""
        self._right_ix = self._manager.get_count() + self.RIGHT_MARGIN_BARS
        self._update_x_range()

    def _update_plot_limits(self) -> None:
        """Allow the pan/zoom limit to include the small right-side margin."""
        xmax: float = self._manager.get_count() + self.RIGHT_MARGIN_BARS
        for item, plot in self._item_plot_map.items():
            min_value, max_value = item.get_y_range()
            plot.setLimits(xMin=-1, xMax=xmax, yMin=min_value, yMax=max_value)


class ChartWizardWidget(QtWidgets.QWidget):
    """K线图表控件"""

    signal_tick: QtCore.Signal = QtCore.Signal(Event)
    signal_spread: QtCore.Signal = QtCore.Signal(Event)
    signal_history: QtCore.Signal = QtCore.Signal(Event)
    signal_prev_day: QtCore.Signal = QtCore.Signal(Event)

    def __init__(self, main_engine: MainEngine, event_engine: EventEngine) -> None:
        """构造函数"""
        super().__init__()

        self.main_engine: MainEngine = main_engine
        self.event_engine: EventEngine = event_engine
        self.chart_engine: ChartWizardEngine = main_engine.get_engine(APP_NAME)

        self.bgs: dict[str, BarGenerator] = {}
        self.charts: dict[str, ChartWidget] = {}

        # Track which symbols have finished loading history and seeding their
        # BarGenerator. Must be per-symbol: a shared flag lets ticks for a
        # newly-opened chart be processed before its history seeds the window
        # bar, so the first tick creates the forming window with open=current
        # price and the later history seed can no longer fix the open.
        self.history_inited: set[str] = set()
        # Pending first click while defining a manual range trend line:
        # (chart, start_bar_index) or None.
        self._range_start: tuple[ChartWidget, int] | None = None
        self.init_ui()
        self.register_event()

    def init_ui(self) -> None:
        """初始化界面"""
        self.setWindowTitle("株価チャート")

        self.tab: QtWidgets.QTabWidget = QtWidgets.QTabWidget()

        self.tab.setTabsClosable(True)
        self.tab.tabCloseRequested.connect(self.close_tab)

        self.symbol_line: QtWidgets.QComboBox = QtWidgets.QComboBox()
        self.symbol_line.addItems(["nk-2701.JPX", "nk-2702.JPX"])

        self.interval_combo: QtWidgets.QComboBox = QtWidgets.QComboBox()
        self.interval_combo.setSizeAdjustPolicy(
            QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        self.interval_combo.setMinimumContentsLength(5)
        self.interval_combo.setMinimumWidth(80)
        self.interval_combo.view().setMinimumWidth(80)
        for interval in [
            Interval.MINUTE,
            Interval.MINUTE5,
            Interval.MINUTE15,
            Interval.MINUTE30,
            Interval.HOUR,
            Interval.HOUR2,
            Interval.HOUR4,
        ]:
            self.interval_combo.addItem(interval.value, interval)
        self.interval_combo.setCurrentIndex(
            self.interval_combo.findData(Interval.HOUR)
        )

        self.days_spin: QtWidgets.QSpinBox = QtWidgets.QSpinBox()
        self.days_spin.setMinimum(3)
        self.days_spin.setMaximum(365)
        self.days_spin.setValue(45)
        self.days_spin.setSuffix("日")

        self.button: QtWidgets.QPushButton = QtWidgets.QPushButton("新規チャート")
        self.button.clicked.connect(self.new_chart)

        # Toggle the delta 0.15P/0.08C (d002) put/call IV series on the IV subplot.
        # Δ0.1 と同じく、プットとコールを別々に出し入れする。
        self.d002_put_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("Δ0.15Put")
        self.d002_call_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("Δ0.08Call")
        for box in (self.d002_put_check, self.d002_call_check):
            box.setChecked(False)
            box.setToolTip("プットΔ0.15 / コールΔ0.08 の前日比IV")
            box.toggled.connect(self._on_d002_toggled)

        # IV subplot: which series are drawn and how solid their fills are.
        self.iv_atm_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("ATM")
        # Put / Call は Δ0.1 の系列。隣の Δ0.15P/0.08C と並ぶので、どちらのデルタか
        # 分かるように札にも入れておく。
        self.iv_put_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("Δ0.1Put")
        self.iv_call_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("Δ0.1Call")
        # ATM の面の上下: 前日比IVから「滑り」を除いた、ボラ水準そのものの動き
        self.iv_level_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("面")
        self.iv_level_check.setToolTip(
            "ATMの面の上下（前日比IV − 滑り）。\n"
            "先物が動いてスマイル上を滑っただけの見かけの変化を除いた、\n"
            "ボラそのものが買われた／売られた分。"
        )
        # 先物σ: 先物が 0σ（前日終値）から何σ離れているか。IVではないが、
        # 滑りはこれにほぼ比例するので、同じ物差しに並べて見比べられる。
        self.iv_sigma_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("σ")
        self.iv_sigma_check.setToolTip(
            "先物の現在値が 0σ（前日終値）から何σ離れているか。\n"
            "σ = (現在値 − 前日終値) / (前日終値 × ATM日率IV)。\n"
            "PUTの滑りはこのσにほぼ 1:1 で比例するので、PUTの棒が\n"
            "この棒より伸びていれば、滑りでは説明できない買いが入っています。"
        )

        # 日経VIの前日比（VIポイント）。エントリー判定と同じ。
        self.iv_vi_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("日経VI")
        self.iv_vi_check.setToolTip(
            "日経VIの前日比（VIポイント）。基準はIVと同じ前日の引け\n"
            "（基準固定なら直近の引け）の時点の日経VI。"
        )
        # VI 1限月の前日比（VIポイント）。エントリー判定と同じ。
        self.iv_vi_m1_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("VI 1限月")
        self.iv_vi_m1_check.setToolTip(
            "1限月のオプションだけで計算したVI（先物の足の n225_vi_m1）の前日比\n"
            "（VIポイント）。基準の取り方は日経VI と同じ。\n"
            "限月が替わる所では値が飛びます。"
        )

        for box in (
            self.iv_atm_check, self.iv_put_check,
            self.iv_call_check, self.iv_level_check, self.iv_sigma_check,
            self.iv_vi_check, self.iv_vi_m1_check,
        ):
            # ATM と 面の上下 は互いにほぼ重なるので、既定では両方とも
            # 出さず、ウィング（Put / Call）だけを出す。
            # 初期値は connect の前に入れる。
            box.setChecked(box not in (
                self.iv_atm_check, self.iv_level_check,
            ))
            if box not in (
                self.iv_sigma_check, self.iv_vi_check, self.iv_vi_m1_check,
            ):
                box.setToolTip("IVパネルのこの系列の表示/非表示")
            box.toggled.connect(self._on_iv_series_toggled)

        # 前日比IVを棒ではなく線で描く（エントリー判定の「線」と同じ）
        self.iv_line_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("線")
        self.iv_line_check.setChecked(True)
        self.iv_line_check.setToolTip(
            "IVパネルを線で描きます（OFFで棒）。\n"
            "基準固定がOFFのときは、基準が入れ替わる17:00で線を切ります。\n"
            "行使価格が入れ替わった足へつなぐ線は破線です。"
        )
        self.iv_line_check.toggled.connect(self._on_iv_line_toggled)

        # デルタ線 / ピン留め線（エントリー判定と同じ切替）。どの系列を出すかは
        # ATM / Δ0.1 / Δ0.15P/0.08C のチェックに従い、こちらは線の種類を選ぶ。
        self.iv_delta_lines_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("デルタ線")
        self.iv_delta_lines_check.setChecked(False)
        self.iv_delta_lines_check.setToolTip(
            "ATM / Δ0.1 / Δ0.15P/0.08C のデルタ線（足ごとにその時のΔで行使価格を\n"
            "選び直す線）の表示/非表示。ピン留め線だけ見たいときにOFF。"
        )
        self.iv_pinned_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("ピン留め")
        self.iv_pinned_check.setChecked(True)
        self.iv_pinned_check.setToolTip(
            "ピン留め線（固定行使価格）。最新の足の ATM / Δ0.1 / Δ0.15P/0.08C の行使価格に\n"
            "固定し、その銘柄の前日比IVを追います（破線）。過去の値はDBの15分足\n"
            "（表示期間すべて）、形成中の足はティックでOptionMasterの\n"
            "チェーンから更新します。行使価格は「新規チャート」や基準固定の切替で\n"
            "付け直します。※15分足より細かい足では、その足を含む15分足の値です。"
        )
        for box in (self.iv_delta_lines_check, self.iv_pinned_check):
            box.toggled.connect(self._on_iv_line_kinds_toggled)

        self.iv_alpha_spin: QtWidgets.QDoubleSpinBox = QtWidgets.QDoubleSpinBox()
        self.iv_alpha_spin.setRange(0.05, 1.00)
        self.iv_alpha_spin.setSingleStep(0.05)
        self.iv_alpha_spin.setDecimals(2)
        self.iv_alpha_spin.setValue(0.45)
        self.iv_alpha_spin.setFixedWidth(65)
        self.iv_alpha_spin.setToolTip(
            "IVバーの塗りの不透明度。小さいほど重なった系列が透けて見えます。"
        )
        self.iv_alpha_spin.valueChanged.connect(self._on_iv_alpha_changed)

        # 先物 : IV のパネルの高さの比（エントリー判定の「高さ」と同じ選択肢）。
        # 標準は今の並び（足の高さは成り行き、IVは最大800px）のまま。
        self.panel_ratio_combo: QtWidgets.QComboBox = QtWidgets.QComboBox()
        for name, share in PANEL_RATIOS:
            self.panel_ratio_combo.addItem(name, share)
        self.panel_ratio_combo.setToolTip(
            "先物 : 前日比IV のパネルの高さの比。\n"
            "標準から、前日比IVを高く・先物を低くする向きに選べます。"
        )
        saved_ratio: dict = load_json(PANEL_RATIO_SETTING_FILENAME) or {}
        ratio_index: int = self.panel_ratio_combo.findText(saved_ratio.get("panel_ratio", ""))
        if ratio_index >= 0:
            self.panel_ratio_combo.setCurrentIndex(ratio_index)
        self.panel_ratio_combo.currentIndexChanged.connect(self._on_panel_ratio_changed)

        # 比較先の営業日数。1 = 前日比（毎日0から描き直される）。数日単位で
        # IV水準がどちらに動いたかを見たいときに増やす。
        # 基準日を全バー共通に固定するか、各足の前日にするか（既定）。
        self.fixed_ref_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("基準固定")
        self.fixed_ref_check.setChecked(False)
        self.fixed_ref_check.setToolTip(
            "ON : 全バーを同じ1本の引け（上の基準日）を0として描く。\n"
            "     履歴も今日も同じ0基準なので、数日〜数週間のIV水準の\n"
            "     トレンドがそのまま読めます。\n"
            "OFF: 各足をそれぞれの前日と比べる（エントリー判定と同じ前日比）。\n"
            "     1日の中の動きは正確ですが、毎日0から描き直されます。"
        )
        self.fixed_ref_check.toggled.connect(self._on_fixed_ref_toggled)

        # Toggle the strike-roll (prev|now) labels on the IV subplot.
        self.strike_roll_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("行使価格変更")
        self.strike_roll_check.setChecked(True)
        self.strike_roll_check.toggled.connect(self._on_strike_roll_toggled)

        # ▲ IV-expansion entry signals on the IV subplot (ATM + both wings
        # rising together, roll-adjusted, held for 3 bars).
        self.entry_signal_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("▲エントリー")
        self.entry_signal_check.setChecked(True)
        self.entry_signal_check.setToolTip(
            "ATM IVと両ウィング(Δ0.1 Put/Call)が揃って上昇し、3本維持した点に▲を表示。\n"
            "行使価格変更の段差・寄り付き30分・薄商いは除外（騙し対策）。"
        )
        self.entry_signal_check.toggled.connect(self._on_entry_signal_toggled)

        # Auto pivot trend lines (support/resistance) on the candle chart.
        self.trend_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("トレンドライン")
        self.trend_check.setChecked(False)
        self.trend_check.toggled.connect(self._on_trend_toggled)

        # Show/hide the cursor cross-hair lines + labels (candle/iv_item/volume).
        self.cursor_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("カーソル")
        self.cursor_check.setChecked(False)
        self.cursor_check.toggled.connect(self._on_cursor_toggled)

        # Show/hide the last-price horizontal line + right-edge price tag.
        self.last_price_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("現在値")
        self.last_price_check.setChecked(True)
        self.last_price_check.toggled.connect(self._on_last_price_toggled)

        # Every-500-yen round-number horizontal grid lines (dark grey).
        self.round_lines_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("500円ライン")
        self.round_lines_check.setChecked(True)
        self.round_lines_check.setToolTip("500円刻みの水平ライン（節目）を表示")
        self.round_lines_check.toggled.connect(self._on_round_lines_toggled)

        # Manual range trend-line tool: while checked, click a start bar then an
        # end bar to add a support+resistance pair for that range. Right-click a
        # manual line to delete it.
        self.range_trend_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("範囲トレンド")
        self.range_trend_check.setChecked(False)
        self.range_trend_check.setToolTip(
            "ONの間: 開始バー→終了バーをクリックで範囲トレンド線を追加。\n"
            "追加した線を右クリックで削除。"
        )
        self.range_trend_check.toggled.connect(self._on_range_trend_toggled)

        # Re-read the previous session's option data (e.g. after editing bars
        # in the database) without restarting the app. Updates this window's IV
        # series and OptionMaster's IV curve window alike.
        self.reload_prev_button: QtWidgets.QPushButton = QtWidgets.QPushButton(
            "前日データ再読込"
        )
        self.reload_prev_button.setToolTip(
            "前日オプションデータをDBから再読込し、IV時系列を再計算します。"
        )
        self.reload_prev_button.clicked.connect(self._on_reload_prev_day)

        # Tick更新（エントリー判定と同じ）: ON の間はティックで形成中の足を
        # 動かす。OFF にすると読み込んだ履歴のまま止める。
        self.tick_check: QtWidgets.QCheckBox = QtWidgets.QCheckBox("Tick更新")
        self.tick_check.setChecked(True)
        self.tick_check.setToolTip(
            "ティックが来るたびに、形成中の足をライブ値で更新します。\n"
            "休場の時間帯（06:00〜08:45、15:45〜17:00、週末、休場モード）の\n"
            "ティックでは新しい足を作りません。"
        )

        hbox: QtWidgets.QHBoxLayout = QtWidgets.QHBoxLayout()
        hbox.addWidget(QtWidgets.QLabel("期間"))
        hbox.addWidget(self.days_spin)
        hbox.addWidget(QtWidgets.QLabel("銘柄コード"))
        hbox.addWidget(self.symbol_line)
        hbox.addWidget(QtWidgets.QLabel("時間足"))
        hbox.addWidget(self.interval_combo)
        hbox.addWidget(self.button)
        hbox.addWidget(self.strike_roll_check)
        hbox.addWidget(self.entry_signal_check)
        hbox.addWidget(QtWidgets.QLabel("IV"))
        hbox.addWidget(self.iv_atm_check)
        hbox.addWidget(self.iv_put_check)
        hbox.addWidget(self.iv_call_check)
        hbox.addWidget(self.iv_level_check)
        hbox.addWidget(self.iv_sigma_check)
        hbox.addWidget(self.iv_vi_check)
        hbox.addWidget(self.iv_vi_m1_check)
        # Δ0.15P/0.08C は IV系列の並びの最後へ
        # （エントリー判定と同じ順番: ATM / Δ0.1 / 面 / σ / Δ0.15P/0.08C）
        hbox.addWidget(self.d002_put_check)
        hbox.addWidget(self.d002_call_check)
        hbox.addWidget(self.iv_delta_lines_check)
        hbox.addWidget(self.iv_pinned_check)
        hbox.addWidget(self.iv_line_check)
        hbox.addWidget(QtWidgets.QLabel("透明度"))
        hbox.addWidget(self.iv_alpha_spin)
        hbox.addWidget(QtWidgets.QLabel("高さ"))
        hbox.addWidget(self.panel_ratio_combo)
        hbox.addWidget(self.trend_check)
        hbox.addWidget(self.cursor_check)
        hbox.addWidget(self.last_price_check)
        hbox.addWidget(self.round_lines_check)
        hbox.addWidget(self.range_trend_check)
        hbox.addWidget(self.reload_prev_button)
        hbox.addWidget(self.tick_check)
        hbox.addStretch()
        # よく切り替えるので右端（Y軸の上）に置く
        hbox.addWidget(self.fixed_ref_check)

        vbox: QtWidgets.QVBoxLayout = QtWidgets.QVBoxLayout()
        vbox.addLayout(hbox)
        vbox.addWidget(self.tab)

        self.setLayout(vbox)

    def create_chart(self) -> ChartWidget:
        """创建图表对象"""
        chart: ChartWidget = CustomChartWidget(self.main_engine)
        chart.add_plot("candle", hide_x_axis=True)
        chart.add_plot("otm_strike_iv", maximum_height=800, hide_x_axis=True)
        chart.add_plot("volume", maximum_height=100)

        # IVパネルの右目盛りは0.5刻み＋薄い横線にする（エントリー判定の
        # 前日比IVと同じ読み方ができるように）。目盛りを差し替えるので、
        # add_plot が右軸に入れていた幅と字体はここで入れ直す。
        iv_plot: pg.PlotItem = chart._plots["otm_strike_iv"]
        iv_plot.setAxisItems({"right": IvAxisItem(orientation="right")})
        iv_axis: pg.AxisItem = iv_plot.getAxis("right")
        iv_axis.setWidth(60)
        iv_axis.tickFont = NORMAL_FONT
        iv_axis.setStyle(tickFont=NORMAL_FONT)
        iv_axis.setGrid(28)                 # 0〜255。足や±0.5σ線より薄く
        iv_plot.hideAxis("left")

        chart.add_item(CandleItem, "candle", "candle")
        # Trend-line overlay shares the candle plot (added after candle so it
        # draws on top). Its y-range delegates to the candle item.
        chart.add_item(TrendLineItem, "trend", "candle")
        chart.add_item(IvItem, "otm_strike_iv", "otm_strike_iv")
        chart.add_item(VolumeItem, "volume", "volume")

        # set IvItem prev iv type
        chart._items["otm_strike_iv"].prev_iv_type = OptionPrevIvType.SAME_STRIKE
        # apply the current Δ0.15P/0.08C toggle state to the new chart's IvItem
        chart._items["otm_strike_iv"].show_delta002_put = self.d002_put_check.isChecked()
        chart._items["otm_strike_iv"].show_delta002_call = self.d002_call_check.isChecked()
        # apply the current strike-roll label toggle state
        chart._items["otm_strike_iv"].show_strike_roll = self.strike_roll_check.isChecked()
        # apply the current ▲ entry-signal toggle state
        chart._items["otm_strike_iv"].show_entry_signal = self.entry_signal_check.isChecked()
        # apply the current IV bar settings
        chart._items["otm_strike_iv"].fill_alpha = self.iv_alpha_spin.value()
        chart._items["otm_strike_iv"].show_atm = self.iv_atm_check.isChecked()
        chart._items["otm_strike_iv"].show_put = self.iv_put_check.isChecked()
        chart._items["otm_strike_iv"].show_call = self.iv_call_check.isChecked()
        chart._items["otm_strike_iv"].show_atm_level = self.iv_level_check.isChecked()
        chart._items["otm_strike_iv"].show_sigma = self.iv_sigma_check.isChecked()
        chart._items["otm_strike_iv"].show_vi = self.iv_vi_check.isChecked()
        chart._items["otm_strike_iv"].show_vi_m1 = self.iv_vi_m1_check.isChecked()
        chart._items["otm_strike_iv"].line_mode = self.iv_line_check.isChecked()
        chart._items["otm_strike_iv"].fixed_reference = self.fixed_ref_check.isChecked()
        chart._items["otm_strike_iv"].show_delta_lines = self.iv_delta_lines_check.isChecked()
        chart._items["otm_strike_iv"].show_pinned = self.iv_pinned_check.isChecked()
        # wire the trend overlay: y-range delegation + current toggle states
        trend_item = chart._items["trend"]
        trend_item.candle_item = chart._items["candle"]
        trend_item.show_trend = self.trend_check.isChecked()
        # apply the current last-price line toggle state to the candle item
        chart._items["candle"].set_show_last_price(self.last_price_check.isChecked())
        # apply the current 500-yen round-line toggle state
        chart._items["candle"].set_show_round_lines(self.round_lines_check.isChecked())

        chart.add_cursor()
        # Apply the current cursor show/hide state to the new chart.
        if chart._cursor is not None:
            chart._cursor.set_enabled(self.cursor_check.isChecked())

        # Wire the manual range-trend tool: capture clicks on the candle plot.
        # The right-click context menu is disabled there so right-click can be
        # used to delete manual lines cleanly.
        candle_plot = chart._plots["candle"]
        candle_plot.getViewBox().setMenuEnabled(False)
        candle_plot.scene().sigMouseClicked.connect(
            lambda ev, c=chart: self._on_scene_clicked(c, ev)
        )
        self._apply_panel_ratio(chart)
        return chart

    def _on_panel_ratio_changed(self, _index: int) -> None:
        """「高さ」を変えたら、開いているチャートすべてに当てて保存する。"""
        for chart in self.charts.values():
            self._apply_panel_ratio(chart)
        save_json(
            PANEL_RATIO_SETTING_FILENAME,
            {"panel_ratio": self.panel_ratio_combo.currentText()},
        )

    def _apply_panel_ratio(self, chart: ChartWidget) -> None:
        """先物（candle）と IV（otm_strike_iv）の行の高さを選んだ比にする。

        枚数（volume）は最大100pxのまま、残りを先物とIVで分ける。標準は
        手を加えない元の並び（IVは最大800px）に戻す。
        """
        layout: pg.GraphicsLayout = chart._layout
        grid: QtWidgets.QGraphicsGridLayout = layout.layout
        candle_plot: pg.PlotItem = chart._plots["candle"]
        iv_plot: pg.PlotItem = chart._plots["otm_strike_iv"]
        volume_plot: pg.PlotItem = chart._plots["volume"]

        def row_of(plot: pg.PlotItem) -> int:
            return layout.items[plot][0][0]

        if self.panel_ratio_combo.currentIndex() <= 0:
            # 伸び方は3行とも同じ（Qt は stretch を「未設定」に戻せず、0 を
            # 入れると伸びなくなるので 1 にそろえる。何も設定しない状態と同じ並び）。
            for plot in (candle_plot, iv_plot, volume_plot):
                grid.setRowStretchFactor(row_of(plot), 1)
                plot.setPreferredHeight(-1)
            iv_plot.setMaximumHeight(800)
        else:
            share: float = float(self.panel_ratio_combo.currentData())
            # 伸び方（stretch）と基準の高さ（preferred）の両方を比にそろえると、
            # 窓の高さによらず 先物:IV がその比になる。
            iv_plot.setMaximumHeight(16777215)
            candle_plot.setPreferredHeight(600.0 * share)
            iv_plot.setPreferredHeight(600.0 * (1.0 - share))
            grid.setRowStretchFactor(row_of(candle_plot), max(1, round(share * 1000)))
            grid.setRowStretchFactor(row_of(iv_plot), max(1, round((1.0 - share) * 1000)))
            grid.setRowStretchFactor(row_of(volume_plot), 0)
        grid.invalidate()
        layout.updateGeometry()

    def _on_d002_toggled(self, _checked: bool) -> None:
        """Show/hide the Δ0.15P/0.08C IV series on every open chart's IV subplot."""
        put: bool = self.d002_put_check.isChecked()
        call: bool = self.d002_call_check.isChecked()
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_show_delta002(put, call)
            # Recompute the IV subplot y-range for the new visibility.
            chart._update_y_range()

    def _on_fixed_ref_toggled(self, checked: bool) -> None:
        """基準日を全バー共通に固定するか、各足の前日にするか。"""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_fixed_reference(checked)
            chart._update_y_range()

    def _on_strike_roll_toggled(self, checked: bool) -> None:
        """Show/hide the strike-roll (prev|now) labels on every open chart."""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_show_strike_roll(checked)

    def _on_iv_series_toggled(self, _checked: bool) -> None:
        """Show/hide ATM / Δ0.1 Put / Δ0.1 Call on every open chart's IV row."""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_series_visible(
                    self.iv_atm_check.isChecked(),
                    self.iv_put_check.isChecked(),
                    self.iv_call_check.isChecked(),
                    self.iv_level_check.isChecked(),
                    self.iv_sigma_check.isChecked(),
                    self.iv_vi_check.isChecked(),
                    self.iv_vi_m1_check.isChecked(),
                )
            chart._update_y_range()

    def _on_iv_line_toggled(self, checked: bool) -> None:
        """IVパネルを線で描くか棒で描くか（開いている全チャート）。"""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_line_mode(checked)

    def _on_iv_line_kinds_toggled(self, _checked: bool) -> None:
        """デルタ線 / ピン留め線の表示を、開いている全チャートに反映する。"""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_line_kinds(
                    self.iv_delta_lines_check.isChecked(),
                    self.iv_pinned_check.isChecked(),
                )
            chart._update_y_range()

    def _on_iv_alpha_changed(self, value: float) -> None:
        """Fill opacity of the IV bars on every open chart."""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_fill_alpha(value)

    def _on_entry_signal_toggled(self, checked: bool) -> None:
        """Show/hide the ▲ IV-expansion entry labels on every open chart."""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.set_show_entry_signal(checked)

    def _on_trend_toggled(self, checked: bool) -> None:
        """Show/hide the pivot trend lines on every open chart's candle plot."""
        for chart in self.charts.values():
            item = chart._items.get("trend")
            if isinstance(item, TrendLineItem):
                item.set_show_trend(checked)

    def _on_reload_prev_day(self) -> None:
        """Ask OptionMaster to re-read the previous session's option data.

        The charts are not refreshed here: the engine pushes
        EVENT_OPTION_PREV_DAY_DATA once the data is rebuilt, and
        process_prev_day_event does the refresh — so a reload triggered from
        OptionMaster's IV curve window updates these charts too."""
        option_engine = self.main_engine.get_engine(OPTION_APP_NAME)
        if option_engine is None:
            return
        option_engine.reload_prev_day_option_data()

    def _on_cursor_toggled(self, checked: bool) -> None:
        """Show/hide the cursor cross-hair lines + labels on every open chart."""
        for chart in self.charts.values():
            if chart._cursor is not None:
                chart._cursor.set_enabled(checked)

    def _on_last_price_toggled(self, checked: bool) -> None:
        """Show/hide the last-price line + price tag on every open chart."""
        for chart in self.charts.values():
            item = chart._items.get("candle")
            if isinstance(item, CandleItem):
                item.set_show_last_price(checked)

    def _on_round_lines_toggled(self, checked: bool) -> None:
        """Show/hide the 500-yen round-number lines on every open chart."""
        for chart in self.charts.values():
            item = chart._items.get("candle")
            if isinstance(item, CandleItem):
                item.set_show_round_lines(checked)

    def _on_range_trend_toggled(self, checked: bool) -> None:
        """Reset any half-finished range selection when the tool is toggled."""
        self._range_start = None

    def _on_scene_clicked(self, chart: ChartWidget, event) -> None:
        """Handle clicks on a chart's candle plot for the manual range-trend
        tool: left-click picks start then end bar; right-click deletes the
        nearest manual line."""
        trend = chart._items.get("trend")
        if not isinstance(trend, TrendLineItem):
            return
        candle_plot = chart._plots.get("candle")
        if candle_plot is None:
            return
        vb = candle_plot.getViewBox()
        scene_pos = event.scenePos()
        if not vb.sceneBoundingRect().contains(scene_pos):
            return
        pt = vb.mapSceneToView(scene_pos)

        try:
            button = event.button()
        except Exception:
            return

        # Right-click: delete the nearest manual line (always available).
        if button == QtCore.Qt.MouseButton.RightButton:
            if trend.remove_manual_at(pt.x(), pt.y(), vb):
                self._save_trendlines(chart)
                event.accept()
            return

        # Left-click while the tool is active: pick start then end bar.
        if button != QtCore.Qt.MouseButton.LeftButton:
            return
        if not self.range_trend_check.isChecked():
            return

        x: int = int(round(pt.x()))
        if self._range_start is None or self._range_start[0] is not chart:
            self._range_start = (chart, x)
        else:
            start_x: int = self._range_start[1]
            self._range_start = None
            trend.add_manual_range(start_x, x)
            self._save_trendlines(chart)
        event.accept()

    # ------------------------------------------------------- trendline persistence
    def _load_trendlines_file(self) -> dict:
        """Load the saved manual trend lines ({vt_symbol: [[start_iso, end_iso], ...]})."""
        try:
            data = load_json(TRENDLINE_SETTING_FILENAME)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_trendlines(self, chart: ChartWidget) -> None:
        """Persist a chart's manual trend lines, keyed by symbol, as the
        start/end bar datetimes (indices aren't stable across restarts)."""
        symbol = next((s for s, c in self.charts.items() if c is chart), None)
        if symbol is None:
            return
        trend = chart._items.get("trend")
        if not isinstance(trend, TrendLineItem):
            return
        manager = chart._manager
        pairs: list[list[str]] = []
        for a, b in trend._manual_ranges:
            da = manager.get_datetime(a)
            db = manager.get_datetime(b)
            if da is None or db is None:
                continue
            pairs.append([da.isoformat(), db.isoformat()])

        data = self._load_trendlines_file()
        if pairs:
            data[symbol] = pairs
        else:
            data.pop(symbol, None)
        save_json(TRENDLINE_SETTING_FILENAME, data)

    def _restore_trendlines(self, symbol: str, chart: ChartWidget) -> None:
        """Re-add a symbol's saved manual trend lines after its history loads,
        mapping the saved datetimes back to the nearest current bar index."""
        trend = chart._items.get("trend")
        if not isinstance(trend, TrendLineItem):
            return
        pairs = self._load_trendlines_file().get(symbol, [])
        manager = chart._manager
        ranges: list[tuple[int, int]] = []
        for item in pairs:
            try:
                s_dt = datetime.fromisoformat(item[0])
                e_dt = datetime.fromisoformat(item[1])
            except (ValueError, TypeError, IndexError):
                continue
            s_ix = self._nearest_index(manager, s_dt)
            e_ix = self._nearest_index(manager, e_dt)
            if s_ix is not None and e_ix is not None and abs(e_ix - s_ix) >= 2:
                ranges.append((s_ix, e_ix))
        trend.set_manual_ranges(ranges)

    @staticmethod
    def _nearest_index(manager, dt: datetime) -> int | None:
        """Index of the bar at `dt`, or the nearest bar if `dt` isn't present
        (e.g. the window rolled since the line was saved)."""
        ix = manager.get_index(dt)
        if ix is not None:
            return ix
        bars = manager.get_all_bars()
        if not bars:
            return None
        best_ix: int | None = None
        best_diff: float | None = None
        for i, bar in enumerate(bars):
            diff = abs((bar.datetime - dt).total_seconds())
            if best_diff is None or diff < best_diff:
                best_diff, best_ix = diff, i
        return best_ix

    def show(self) -> None:
        """最大化显示"""
        self.showMaximized()

    def close_tab(self, index: int) -> None:
        """关闭标签"""
        vt_symbol: str = self.tab.tabText(index)

        self.tab.removeTab(index)
        self.charts.pop(vt_symbol)
        self.bgs.pop(vt_symbol)
        # Drop init flag so a reopened chart re-seeds its window from history
        # before live ticks are applied.
        self.history_inited.discard(vt_symbol)

    def new_chart(self) -> None:
        """创建新的图表"""
        # Filter invalid vt_symbol
        vt_symbol: str = self.symbol_line.currentText()
        if not vt_symbol:
            return

        if vt_symbol in self.charts:
            return

        if "LOCAL" not in vt_symbol:
            contract: ContractData | None = self.main_engine.get_contract(vt_symbol)
            if not contract:
                return

        interval: Interval = self.interval_combo.currentData()

        # Create new chart
        bg_kwargs: dict = {
            "on_bar": self.on_bar,
            "on_window_bar": self.on_10min_bar,
            "interval": interval,
        }
        if interval == Interval.DAILY:
            bg_kwargs["daily_end"] = time(15, 45)
        self.bgs[vt_symbol] = BarGenerator(**bg_kwargs)
        self.bgs[vt_symbol].main_engine = self.main_engine

        chart: ChartWidget = self.create_chart()
        # カーソルの時刻を「始まり–終わり」で出すための足の幅（日足は 0＝日時だけ）
        chart.set_interval_minutes(
            INTERVAL_WINDOW_MAP.get(interval, 0)
            or INTERVAL_HOUR_WINDOW_MAP.get(interval, 0) * 60
        )
        self.charts[vt_symbol] = chart

        self.tab.addTab(chart, vt_symbol)

        # Query history data
        end: datetime = datetime.now(ZoneInfo(get_localzone_name()))
        start: datetime = end - timedelta(days=self.days_spin.value())

        self.chart_engine.query_history(
            vt_symbol,
            interval,
            start,
            end
        )

    def register_event(self) -> None:
        """注册事件监听"""
        self.signal_tick.connect(self.process_tick_event)
        self.signal_history.connect(self.process_history_event)
        self.signal_spread.connect(self.process_spread_event)
        self.signal_prev_day.connect(self.process_prev_day_event)

        self.event_engine.register(EVENT_CHART_HISTORY, self.signal_history.emit)
        self.event_engine.register(EVENT_TICK, self.signal_tick.emit)
        self.event_engine.register(EVENT_SPREAD_DATA, self.signal_spread.emit)
        self.event_engine.register(EVENT_OPTION_PREV_DAY_DATA, self.signal_prev_day.emit)

    def process_prev_day_event(self, event: Event) -> None:
        """OptionMaster reloaded the previous session's option data.

        The IV subplot plots 今日IV − 前日IV and caches it per bar, so drop
        those caches and redraw every open chart with the new baseline."""
        for chart in self.charts.values():
            item = chart._items.get("otm_strike_iv")
            if isinstance(item, IvItem):
                item.reload_prev_day_data()
            chart._update_y_range()

    def process_tick_event(self, event: Event) -> None:
        """处理Tick事件"""
        if not self.tick_check.isChecked():
            return
        tick: TickData = event.data
        bg: BarGenerator | None = self.bgs.get(tick.vt_symbol, None)

        if bg and tick.vt_symbol in self.history_inited:
            if not self._market_open():
                return              # 休場中のティックで新しい足を作らない
            bg.update_tick(tick)

            chart: ChartWidget = self.charts[tick.vt_symbol]
            bar: BarData = None
            # DAILY has no window value (not in the minute/hour maps) but must
            # still be aggregated into the current daily bar; otherwise the raw
            # 1-minute bar is pushed and a new bar is appended every minute.
            if bg.window > 0 or bg.interval == Interval.DAILY:
                # Update 1 minute bar into the current window / daily bar
                bar = copy(bg.bar)
                bg.update_bar(bar)
                # The daily path clears window_bar when a bar completes at
                # daily_end; nothing new to render for that tick.
                if bg.window_bar is None:
                    return
                bar = copy(bg.window_bar)
            else:
                bar = copy(bg.bar)
            bar.datetime = bar.datetime.replace(second=0, microsecond=0)
            chart.update_bar(bar)

    def _market_open(self) -> bool:
        """立会中か。時刻（jpx_market_open）と、KBSゲートウェイの休場モード
        （祝日など。データ記録と同じ判定）の両方を見る。"""
        gateway = self.main_engine.get_gateway("KBS")
        if gateway is not None and getattr(gateway, "market_closed_mode", False):
            return False
        return jpx_market_open(datetime.now())

    def process_history_event(self, event: Event) -> None:
        """处理历史事件"""
        history: list[BarData] = event.data
        if not history:
            return

        bar: BarData = history[0]
        chart: ChartWidget = self.charts[bar.vt_symbol]
        chart.update_history(history)

        # Restore any saved manual trend lines now that bars (and their
        # datetime→index map) are loaded.
        self._restore_trendlines(bar.vt_symbol, chart)

        # update last bar into x minute window
        bar = history[-1]
        bg: Optional[BarGenerator] = self.bgs.get(bar.vt_symbol, None)
        if bg:
            bg.update_bar(bar)
        self.history_inited.add(bar.vt_symbol)

        # Subscribe following data update
        contract: ContractData | None = self.main_engine.get_contract(bar.vt_symbol)
        if contract:
            req: SubscribeRequest = SubscribeRequest(
                contract.symbol,
                contract.exchange
            )
            self.main_engine.subscribe(req, contract.gateway_name)

    def process_spread_event(self, event: Event) -> None:
        """处理价差事件"""
        spread_item: SpreadItem = event.data
        tick: TickData = TickData(
            symbol=spread_item.name,
            exchange=Exchange.LOCAL,
            datetime=spread_item.datetime,
            name=spread_item.name,
            last_price=(spread_item.bid_price + spread_item.ask_price) / 2,
            bid_price_1=spread_item.bid_price,
            ask_price_1=spread_item.ask_price,
            bid_volume_1=spread_item.bid_volume,
            ask_volume_1=spread_item.ask_volume,
            gateway_name="SPREAD"
        )

        bg: BarGenerator | None = self.bgs.get(tick.vt_symbol, None)
        if bg:
            bg.update_tick(tick)

            chart: ChartWidget = self.charts[tick.vt_symbol]
            bar: BarData = copy(bg.bar)
            bar.datetime = bar.datetime.replace(second=0, microsecond=0)
            chart.update_bar(bar)

    def on_bar(self, bar: BarData, new_minute: bool = True) -> None:
        """K线合成回调"""
        # chart: ChartWidget = self.charts[bar.vt_symbol]
        # chart.update_bar(bar)
        # self.bg.update_bar(bar)

    def on_10min_bar(self, bar: BarData):
        """"""
        # chart: ChartWidget = self.charts[bar.vt_symbol]
        # chart.update_bar(bar)
