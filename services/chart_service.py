"""Shared Plotly candlestick chart builder and daily change helpers."""

from __future__ import annotations

from collections.abc import Sequence

from indicators import (
    calculate_bollinger_bands,
    calculate_kd,
    calculate_macd,
    calculate_rsi,
)

DAILY_DIRECTION_COLORS = {
    1: "#d62728",
    0: "#808080",
    -1: "#2ca02c",
}
CANDLE_HOVER_INFO = "all"

KLINE_INDICATOR_OPTIONS: tuple[tuple[str, str], ...] = (
    ("bb", "布林通道 (20, 2)"),
    ("inst", "法人買賣超副圖"),
    ("macd", "MACD (12, 26, 9)"),
    ("kd", "KD (9, 3, 3)"),
    ("rsi", "RSI (14)"),
)


def _ma(values: Sequence[float], window: int) -> float | None:
    """Calculate the simple moving average over the trailing window."""
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def _daily_change_info(
    opens: list[float | None],
    closes: list[float],
    *,
    previous_close: float | None = None,
) -> tuple[list[str], list[int]]:
    """Return prior-close percentage labels and directions for each bar."""
    labels: list[str] = []
    directions: list[int] = []
    prior = previous_close
    for opening, close in zip(opens, closes, strict=True):
        if prior is not None and prior != 0:
            change_pct = (close / prior - 1.0) * 100.0
            direction = 1 if change_pct > 0 else -1 if change_pct < 0 else 0
            labels.append(f"{change_pct:+.2f}%")
        else:
            direction = (
                1
                if opening is not None and close > opening
                else -1
                if opening is not None and close < opening
                else 0
            )
            labels.append("無前日資料")
        directions.append(direction)
        prior = close
    return labels, directions


def _volume_change_directions(volumes: list[float | None]) -> list[int]:
    """Return whether each day's market volume rose, fell, or stayed flat."""
    directions: list[int] = []
    previous: float | None = None
    for volume in volumes:
        if volume is None or previous is None:
            direction = 0
        else:
            direction = 1 if volume > previous else -1 if volume < previous else 0
        directions.append(direction)
        previous = volume
    return directions


def build_kline_plot_json(
    bars: Sequence[object],
    *,
    max_display_bars: int = 60,
    selected_indicators: Sequence[str] = (),
    inst_chart_rows: Sequence[object] = (),
    base_height: int = 660,
) -> str | None:
    """Build a Plotly JSON candlestick + volume + optional indicator chart."""
    if not bars:
        return None

    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    chart_bars = list(bars[-max_display_bars:])
    tail_n = len(chart_bars)
    x = [b.date for b in chart_bars]  # type: ignore[attr-defined]
    o = [b.open for b in chart_bars]  # type: ignore[attr-defined]
    h = [b.high for b in chart_bars]  # type: ignore[attr-defined]
    lows = [b.low for b in chart_bars]  # type: ignore[attr-defined]
    c = [b.close for b in chart_bars]  # type: ignore[attr-defined]
    v = [b.volume for b in chart_bars]  # type: ignore[attr-defined]
    previous_close = (
        bars[-(max_display_bars + 1)].close  # type: ignore[attr-defined]
        if len(bars) > tail_n
        else None
    )
    daily_change_labels, daily_directions = _daily_change_info(
        o, c, previous_close=previous_close
    )

    full_h = [b.high for b in bars]  # type: ignore[attr-defined]
    full_l = [b.low for b in bars]  # type: ignore[attr-defined]
    full_c = [b.close for b in bars]  # type: ignore[attr-defined]

    selected_set = set(selected_indicators)
    extra_panels = [
        panel
        for panel in ("inst", "macd", "kd", "rsi")
        if panel in selected_set
    ]
    row_weights = [3.2, 1.0] + [1.15] * len(extra_panels)
    total_weight = sum(row_weights)
    row_heights = [w / total_weight for w in row_weights]
    total_rows = len(row_weights)
    v_spacing = min(0.04, 0.25 / max(total_rows - 1, 1))

    fig = make_subplots(
        rows=total_rows,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=v_spacing,
        row_heights=row_heights,
    )

    for direction, trace_name in (
        (1, "上漲K棒"),
        (-1, "下跌K棒"),
        (0, "平盤K棒"),
    ):
        mask = [
            item_direction == direction for item_direction in daily_directions
        ]
        if not any(mask):
            continue
        color = DAILY_DIRECTION_COLORS[direction]
        fig.add_trace(
            go.Candlestick(
                x=x,
                open=[
                    val if inc else None
                    for val, inc in zip(o, mask, strict=True)
                ],
                high=[
                    val if inc else None
                    for val, inc in zip(h, mask, strict=True)
                ],
                low=[
                    val if inc else None
                    for val, inc in zip(lows, mask, strict=True)
                ],
                close=[
                    val if inc else None
                    for val, inc in zip(c, mask, strict=True)
                ],
                hovertext=[f"漲跌幅 {label}" for label in daily_change_labels],
                name=trace_name,
                increasing_line_color=color,
                increasing_fillcolor=color,
                decreasing_line_color=color,
                decreasing_fillcolor=color,
                hoverinfo=CANDLE_HOVER_INFO,
            ),
            row=1,
            col=1,
        )

    for window in (5, 10, 20, 60):
        ma_values = [_ma(c[: i + 1], window) for i in range(tail_n)]
        fig.add_trace(
            go.Scatter(x=x, y=ma_values, mode="lines", name=f"MA{window}"),
            row=1,
            col=1,
        )

    if "bb" in selected_set:
        bb = calculate_bollinger_bands(full_c, period=20, num_std=2.0)
        fig.add_trace(
            go.Scatter(
                x=x,
                y=bb["upper"][-tail_n:],
                mode="lines",
                name="BB上軌",
                line=dict(color="rgba(65,105,225,0.65)", width=1, dash="dash"),
            ),
            row=1,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=x,
                y=bb["lower"][-tail_n:],
                mode="lines",
                name="BB下軌",
                line=dict(color="rgba(65,105,225,0.65)", width=1, dash="dash"),
                fill="tonexty",
                fillcolor="rgba(65,105,225,0.08)",
            ),
            row=1,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=x,
                y=bb["mid"][-tail_n:],
                mode="lines",
                name="BB中軌",
                line=dict(color="rgba(100,100,100,0.6)", width=1, dash="dot"),
            ),
            row=1,
            col=1,
        )

    fig.update_yaxes(title_text="價格", row=1, col=1)

    vol_colors = [
        DAILY_DIRECTION_COLORS[direction] for direction in daily_directions
    ]
    fig.add_trace(
        go.Bar(x=x, y=v, marker_color=vol_colors, name="成交量"),
        row=2,
        col=1,
    )
    fig.update_yaxes(title_text="成交量", row=2, col=1)

    for panel_idx, panel in enumerate(extra_panels, start=3):
        if panel == "inst":
            inst_by_date = {str(r["date"]): r for r in inst_chart_rows}  # type: ignore[index]
            f_vals, t_vals, d_vals, tot_vals = [], [], [], []
            for dt_val in x:
                rec = inst_by_date.get(dt_val.isoformat())
                if rec is None:
                    f_vals.append(None)
                    t_vals.append(None)
                    d_vals.append(None)
                    tot_vals.append(None)
                else:
                    f_vals.append(int(rec["foreign_net"]) / 1000.0)  # type: ignore[index]
                    t_vals.append(int(rec["trust_net"]) / 1000.0)  # type: ignore[index]
                    d_vals.append(int(rec["dealer_net"]) / 1000.0)  # type: ignore[index]
                    tot_vals.append(int(rec["total_net"]) / 1000.0)  # type: ignore[index]
            fig.add_trace(
                go.Bar(
                    x=x,
                    y=f_vals,
                    name="外資(張)",
                    marker_color="rgba(31,119,180,0.75)",
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Bar(
                    x=x,
                    y=t_vals,
                    name="投信(張)",
                    marker_color="rgba(255,127,14,0.8)",
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Bar(
                    x=x,
                    y=d_vals,
                    name="自營商(張)",
                    marker_color="rgba(148,103,189,0.75)",
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=tot_vals,
                    mode="lines",
                    name="三大合計(張)",
                    line=dict(color="#111", width=1.4),
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_hline(y=0, line_width=1, line_color="#999", row=panel_idx, col=1)
            fig.update_yaxes(title_text="法人(張)", row=panel_idx, col=1)
        elif panel == "macd":
            macd = calculate_macd(full_c, fast=12, slow=26, signal=9)
            dif = macd["dif"][-tail_n:]
            dea = macd["dea"][-tail_n:]
            hist = macd["hist"][-tail_n:]
            hist_colors = [
                "#d62728" if (val is not None and val >= 0) else "#2ca02c"
                for val in hist
            ]
            fig.add_trace(
                go.Bar(
                    x=x,
                    y=hist,
                    name="MACD柱",
                    marker_color=hist_colors,
                    opacity=0.7,
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=dif,
                    mode="lines",
                    name="DIF",
                    line=dict(color="#1f77b4", width=1.4),
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=dea,
                    mode="lines",
                    name="DEA",
                    line=dict(color="#ff7f0e", width=1.4),
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_hline(y=0, line_width=1, line_color="#999", row=panel_idx, col=1)
            fig.update_yaxes(title_text="MACD", row=panel_idx, col=1)
        elif panel == "kd":
            kd = calculate_kd(full_h, full_l, full_c, period=9)
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=kd["k"][-tail_n:],
                    mode="lines",
                    name="K(9)",
                    line=dict(color="#ff7f0e", width=1.4),
                ),
                row=panel_idx,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=kd["d"][-tail_n:],
                    mode="lines",
                    name="D(9)",
                    line=dict(color="#9467bd", width=1.4),
                ),
                row=panel_idx,
                col=1,
            )
            for level in (20, 80):
                fig.add_hline(
                    y=level,
                    line_width=1,
                    line_dash="dash",
                    line_color="#aaa",
                    row=panel_idx,
                    col=1,
                )
            fig.update_yaxes(
                title_text="KD", range=[0, 100], row=panel_idx, col=1
            )
        elif panel == "rsi":
            rsi = calculate_rsi(full_c, period=14)[-tail_n:]
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=rsi,
                    mode="lines",
                    name="RSI(14)",
                    line=dict(color="#17becf", width=1.5),
                ),
                row=panel_idx,
                col=1,
            )
            for level in (30, 70):
                fig.add_hline(
                    y=level,
                    line_width=1,
                    line_dash="dash",
                    line_color="#aaa",
                    row=panel_idx,
                    col=1,
                )
            fig.update_yaxes(
                title_text="RSI", range=[0, 100], row=panel_idx, col=1
            )

    fig.update_layout(
        xaxis_rangeslider_visible=False,
        barmode="relative",
        height=base_height + 180 * len(extra_panels),
        margin=dict(l=55, r=20, t=55, b=30),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.01,
            xanchor="left",
            x=0,
        ),
    )
    return fig.to_json()
