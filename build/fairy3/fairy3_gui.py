"""
fairy3_gui.py - GUI-тренажер прогноза long / short / hold.

Окно: слева - свечной график с EMA, по центру - скоринг (счет, серия, история),
справа - кнопки выбора (Long / Short / Hold) и управление.
"""

import csv
import json
import random
import sys
import tkinter as tk
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tkinter import messagebox
from typing import List, Sequence

import matplotlib

matplotlib.use("TkAgg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg


def app_base_dir() -> Path:
    """Корневая папка приложения - работает и для .py, и для .exe (PyInstaller)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


# --- Константы по умолчанию -------------------------------------------------
SYMBOL = "BTCUSDT"
DATA_DIR = "data"
LOOKBACK_BARS = 60
REVERSAL_SCAN_BARS = 80       # сколько свечей вперед сканировать в поиске разворота
REVERSAL_MIN_MOVE_PCT = 0.001  # минимальный размах для "сильного" разворота (0.1%)
EMA_FAST_PERIOD = 9
EMA_SLOW_PERIOD = 21
SCORE_FILE = "fairy3_scores.json"


# --- Модель свечи ------------------------------------------------------------

@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


# --- Загрузка данных ---------------------------------------------------------

def read_ohlcv_candles(csv_path: Path) -> List[Candle]:
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    if not rows:
        raise ValueError(f"CSV пустой: {csv_path}")
    candles = []
    for row in rows:
        candles.append(Candle(
            ts=int(row["timestamp"]),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row.get("volume", 0) or 0),
        ))
    candles.sort(key=lambda c: c.ts)
    return candles


def resolve_csv(base_dir: Path, symbol: str) -> Path:
    name = f"{symbol}_1.csv"
    candidates = [
        base_dir / DATA_DIR / name,
        base_dir.parent / DATA_DIR / name,
        base_dir.parent.parent / DATA_DIR / name,
    ]
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        "Не найден файл данных. Проверены пути:\n"
        + "\n".join(str(p) for p in candidates)
    )


# --- Индикаторы --------------------------------------------------------------

def ema(values: Sequence[float], period: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (max(1, period) + 1)
    result = [float(values[0])]
    for v in values[1:]:
        result.append(alpha * float(v) + (1.0 - alpha) * result[-1])
    return result


# --- Логика выбора и оценки --------------------------------------------------

def choose_random_index(candles: List[Candle], lookback: int, scan: int, warmup: int) -> int:
    min_idx = max(lookback, warmup)
    max_idx = len(candles) - scan - 1
    if min_idx > max_idx:
        raise ValueError("Недостаточно данных")
    return random.SystemRandom().randint(min_idx, max_idx)


def find_reversal(candles: List[Candle], start_idx: int, scan_bars: int,
                  min_move_pct: float) -> tuple[str, int]:
    """
    Ищет ближайший сильный разворот после start_idx.
    Возвращает (signal, reversal_idx):
      signal  - 'long' если разворот был на пике (цена сначала росла),
               'short' если на впадине (цена сначала падала),
               'hold'  если разворота не нашлось.
      reversal_idx - индекс свечи, на которой произошел разворот.
    """
    entry_close = candles[start_idx].close
    if entry_close <= 0:
        return "hold", start_idx + 1

    end_idx = min(start_idx + scan_bars, len(candles) - 1)
    if end_idx <= start_idx:
        return "hold", start_idx + 1

    # Ищем пик (high) и впадину (low) в окне сканирования
    best_high = entry_close
    best_high_idx = start_idx
    best_low = entry_close
    best_low_idx = start_idx

    for i in range(start_idx + 1, end_idx + 1):
        c = candles[i]
        if c.high > best_high:
            best_high = c.high
            best_high_idx = i
        if c.low < best_low:
            best_low = c.low
            best_low_idx = i

    up_pct = (best_high / entry_close) - 1.0
    down_pct = 1.0 - (best_low / entry_close)

    # Кто из экстремумов сильнее и пришел первым?
    # Для long: цена ушла вверх на min_move_pct, а потом развернулась вниз.
    #   -> разворот НА пике -> до пика цена росла -> правильный сигнал = long
    # Для short: цена ушла вниз, а потом развернулась вверх.
    #   -> разворот НА впадине -> до впадины цена падала -> правильный сигнал = short

    has_up = up_pct >= min_move_pct
    has_down = down_pct >= min_move_pct

    if has_up and has_down:
        # Оба экстремума сильные: берем тот, что ближе к точке входа
        if best_high_idx <= best_low_idx:
            return "long", best_high_idx
        else:
            return "short", best_low_idx
    elif has_up:
        return "long", best_high_idx
    elif has_down:
        return "short", best_low_idx
    else:
        # Экстремумов нет - flat
        return "hold", end_idx


def format_ts(ts: int) -> str:
    v = int(ts)
    if v > 10_000_000_000:
        return datetime.fromtimestamp(v / 1000, UTC).strftime("%Y-%m-%d %H:%M")
    return datetime.fromtimestamp(v, UTC).strftime("%Y-%m-%d %H:%M")


# --- Скоринг (сохранение на диск) -------------------------------------------

@dataclass
class ScoreBoard:
    total: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    streak: int = 0
    history: List[dict] = field(default_factory=list)

    def record(self, answer: str, actual: str, change_pct: float):
        self.total += 1
        if answer == actual:
            self.wins += 1
            self.streak = max(0, self.streak) + 1
        elif answer == "hold" or actual == "hold":
            self.draws += 1
            self.streak = 0
        else:
            self.losses += 1
            self.streak = min(0, self.streak) - 1
        self.history.append({
            "answer": answer,
            "actual": actual,
            "change_pct": round(change_pct * 100, 3),
            "result": "win" if answer == actual else (
                "draw" if answer == "hold" or actual == "hold" else "loss"
            ),
        })

    @property
    def winrate(self) -> float:
        return (self.wins / self.total * 100) if self.total > 0 else 0.0

    def save(self, path: Path):
        data = {
            "total": self.total,
            "wins": self.wins,
            "losses": self.losses,
            "draws": self.draws,
            "streak": self.streak,
            "history": self.history[-200:],  # последние 200
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "ScoreBoard":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sb = cls(
                total=data.get("total", 0),
                wins=data.get("wins", 0),
                losses=data.get("losses", 0),
                draws=data.get("draws", 0),
                streak=data.get("streak", 0),
                history=data.get("history", []),
            )
            return sb
        except Exception:
            return cls()


# --- Отрисовка свечей на matplotlib axes ------------------------------------

def draw_candles_on_ax(ax, candles: Sequence[Candle], start_x: int = 0):
    for offset, c in enumerate(candles):
        idx = start_x + offset
        is_up = c.close >= c.open
        color = "#1a9850" if is_up else "#d73027"
        # Тень (high-low) - светлый цвет чтобы было видно на темном фоне
        ax.vlines(idx, c.low, c.high, color="#cccccc", linewidth=0.9, zorder=2)
        body_lo = min(c.open, c.close)
        body_hi = max(c.open, c.close)
        body_h = body_hi - body_lo
        if body_h == 0:
            ax.hlines(c.close, idx - 0.25, idx + 0.25, color="#cccccc", linewidth=1, zorder=3)
        else:
            ax.bar(
                idx,
                body_h,
                bottom=body_lo,
                width=0.55,
                color=color,
                edgecolor="#444466",
                linewidth=0.6,
                alpha=0.95,
                align="center",
                zorder=3,
            )


# --- Главное GUI-приложение --------------------------------------------------

class Fairy3App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("fairy3 - Тренажер трейдинга")
        self.root.configure(bg="#1e1e2e")
        self.root.state("zoomed")

        self.base_dir = app_base_dir()
        self.score_path = self.base_dir / SCORE_FILE
        self.scoreboard = ScoreBoard.load(self.score_path)

        # Данные загружаем только при нажатии "Играть", чтобы программа не падала на старте.
        self.candles: List[Candle] = []
        self.ema_fast: List[float] = []
        self.ema_slow: List[float] = []
        self.warmup = max(EMA_SLOW_PERIOD, 14) + 1
        self.data_loaded = False
        self.current_idx: int = 0
        self.current_answer: str | None = None
        self.reversal_signal: str | None = None
        self.reversal_idx: int | None = None
        self.waiting_for_answer = False
        self.in_game = False

        self.menu_frame: tk.Frame | None = None
        self.info_frame: tk.Frame | None = None

        self._build_ui()
        self._build_menu_ui()
        self._build_info_ui()
        self._show_menu()

    # --- UI -----------------------------------------------------------------

    def _build_ui(self):
        # Три колонки: график | скоринг | кнопки
        self.root.columnconfigure(0, weight=5)
        self.root.columnconfigure(1, weight=2)
        self.root.columnconfigure(2, weight=2)
        self.root.rowconfigure(0, weight=1)

        # Левая: график
        self.chart_frame = tk.Frame(self.root, bg="#1e1e2e")
        self.chart_frame.grid(row=0, column=0, sticky="nsew", padx=(6, 3), pady=6)

        self.fig, (self.ax_main, self.ax_ema) = plt.subplots(
            2,
            1,
            figsize=(10, 6),
            gridspec_kw={"height_ratios": [1.5, 1]},
            facecolor="#1e1e2e",
        )
        for ax in (self.ax_main, self.ax_ema):
            ax.set_facecolor("#2a2a3c")
            ax.tick_params(colors="#aaaaaa", labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#444466")

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.chart_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

        # Центр: скоринг
        self.score_frame = tk.Frame(self.root, bg="#252538", relief="ridge", bd=1)
        self.score_frame.grid(row=0, column=1, sticky="nsew", padx=3, pady=6)

        tk.Label(
            self.score_frame,
            text="📊 СКОРИНГ",
            font=("Segoe UI", 16, "bold"),
            bg="#252538",
            fg="#e0e0ff",
        ).pack(pady=(18, 10))

        self.lbl_total = self._score_label("Раундов: 0")
        self.lbl_wins = self._score_label("Побед: 0")
        self.lbl_losses = self._score_label("Поражений: 0")
        self.lbl_draws = self._score_label("Ничьих: 0")
        self.lbl_winrate = self._score_label("Winrate: 0.0%")
        self.lbl_streak = self._score_label("Серия: 0")
        self.lbl_best = self._score_label("Лучшая серия: 0")

        tk.Frame(self.score_frame, bg="#444466", height=2).pack(fill=tk.X, padx=12, pady=12)

        tk.Label(
            self.score_frame,
            text="Последние раунды:",
            font=("Segoe UI", 11),
            bg="#252538",
            fg="#aaaacc",
        ).pack(anchor="w", padx=14)

        self.history_text = tk.Text(
            self.score_frame,
            height=14,
            width=28,
            bg="#1e1e2e",
            fg="#ccccee",
            font=("Consolas", 9),
            bd=0,
            state=tk.DISABLED,
            wrap=tk.WORD,
        )
        self.history_text.pack(fill=tk.BOTH, expand=True, padx=12, pady=(4, 12))

        # Правая: кнопки
        self.btn_frame = tk.Frame(self.root, bg="#252538", relief="ridge", bd=1)
        self.btn_frame.grid(row=0, column=2, sticky="nsew", padx=(3, 6), pady=6)

        tk.Label(
            self.btn_frame,
            text="Ваш прогноз:",
            font=("Segoe UI", 15, "bold"),
            bg="#252538",
            fg="#e0e0ff",
        ).pack(pady=(30, 20))

        self.lbl_info = tk.Label(
            self.btn_frame,
            text="",
            font=("Segoe UI", 10),
            bg="#252538",
            fg="#aaaacc",
            wraplength=220,
            justify="center",
        )
        self.lbl_info.pack(pady=(0, 14))

        btn_style = dict(
            font=("Segoe UI", 16, "bold"),
            width=16,
            height=2,
            relief="flat",
            cursor="hand2",
            activeforeground="#ffffff",
        )

        self.btn_long = tk.Button(
            self.btn_frame,
            text="▲  LONG  (покупка)",
            bg="#1a9850",
            fg="#ffffff",
            activebackground="#15803d",
            command=lambda: self._answer("long"),
            **btn_style,
        )
        self.btn_long.pack(pady=8)

        self.btn_short = tk.Button(
            self.btn_frame,
            text="▼  SHORT  (продажа)",
            bg="#d73027",
            fg="#ffffff",
            activebackground="#b91c1c",
            command=lambda: self._answer("short"),
            **btn_style,
        )
        self.btn_short.pack(pady=8)

        self.btn_hold = tk.Button(
            self.btn_frame,
            text="●  HOLD  (пауза)",
            bg="#4a5568",
            fg="#ffffff",
            activebackground="#374151",
            command=lambda: self._answer("hold"),
            **btn_style,
        )
        self.btn_hold.pack(pady=8)

        tk.Frame(self.btn_frame, bg="#444466", height=2).pack(fill=tk.X, padx=18, pady=20)

        self.lbl_result = tk.Label(
            self.btn_frame,
            text="",
            font=("Segoe UI", 13, "bold"),
            bg="#252538",
            fg="#e0e0ff",
            wraplength=220,
            justify="center",
        )
        self.lbl_result.pack(pady=(0, 10))

        self.btn_next = tk.Button(
            self.btn_frame,
            text="Следующий раунд ->",
            font=("Segoe UI", 12),
            bg="#3b82f6",
            fg="#ffffff",
            activebackground="#2563eb",
            relief="flat",
            cursor="hand2",
            width=18,
            height=1,
            command=self._new_round,
        )
        self.btn_next.pack(pady=10)

        self.btn_menu = tk.Button(
            self.btn_frame,
            text="<- В меню",
            font=("Segoe UI", 11),
            bg="#64748b",
            fg="#ffffff",
            activebackground="#475569",
            relief="flat",
            cursor="hand2",
            width=18,
            height=1,
            command=self._show_menu,
        )
        self.btn_menu.pack(pady=(0, 8))

        # Горячие клавиши
        self.root.bind("1", lambda e: self._answer("long"))
        self.root.bind("2", lambda e: self._answer("short"))
        self.root.bind("3", lambda e: self._answer("hold"))
        self.root.bind("<Return>", lambda e: self._new_round())
        self.root.bind("<space>", lambda e: self._new_round())

    def _build_menu_ui(self):
        self.menu_frame = tk.Frame(self.root, bg="#1e1e2e")

        inner = tk.Frame(self.menu_frame, bg="#252538", relief="ridge", bd=1)
        inner.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.78, relheight=0.88)

        tk.Label(
            inner,
            text="fairy",
            font=("Segoe UI", 144, "bold"),
            bg="#252538",
            fg="#e0e0ff",
        ).place(relx=0.5, rely=0.24, anchor="center")

        btn_style = dict(
            font=("Segoe UI", 56, "bold"),
            width=12,
            height=2,
            relief="flat",
            cursor="hand2",
            fg="#ffffff",
        )

        tk.Button(
            inner,
            text="Играть",
            bg="#1a9850",
            activebackground="#15803d",
            command=self._start_game_from_menu,
            **btn_style,
        ).place(relx=0.5, rely=0.56, anchor="center")
        tk.Button(
            inner,
            text="Ознакомление",
            bg="#3b82f6",
            activebackground="#2563eb",
            command=self._show_info,
            **btn_style,
        ).place(relx=0.5, rely=0.73, anchor="center")

    def _build_info_ui(self):
        self.info_frame = tk.Frame(self.root, bg="#1e1e2e")

        card = tk.Frame(self.info_frame, bg="#252538", relief="ridge", bd=1)
        card.pack(fill=tk.BOTH, expand=True, padx=26, pady=20)

        tk.Label(
            card,
            text="Ознакомление",
            font=("Segoe UI", 34, "bold"),
            bg="#252538",
            fg="#e0e0ff",
        ).pack(pady=(24, 16))

        info_text = tk.Text(
            card,
            bg="#1e1e2e",
            fg="#d7d7ef",
            font=("Segoe UI", 22),
            wrap=tk.WORD,
            bd=0,
            padx=40,
            pady=24,
        )
        info_text.pack(fill=tk.BOTH, expand=True, padx=16, pady=8)

        info_content = (
            "Как пользоваться тренажером\n"
            "\n"
            "1) Нажмите Играть.\n"
            "2) На экране появится график с историей цены актива (биткоин). Желтая точка -"
            " это момент, в котором вы принимаете решение. Все, что правее этой точки, скрыто.\n"
            "3) Ваша задача - угадать, куда пойдет цена дальше. Нажмите одну из кнопок:\n"
            "   ▲  LONG  (покупка) - цена пойдет вверх.\n"
            "   ▼  SHORT  (продажа) - цена пойдет вниз.\n"
            "   ●  HOLD  (пауза) - цена никуда сильно не сдвинется.\n"
            "4) После ответа тренажер откроет, что произошло на самом деле, и покажет вашу статистику.\n"
            "5) Кнопка Следующий раунд - показывает новый фрагмент графика. Статистика не сбрасывается.\n"
            "\n"
            "Что такое свеча?\n"
            "\n"
            "Свеча - это прямоугольник на графике, который показывает, как изменилась цена за одну минуту.\n"
            "Зеленая свеча - цена выросла за эту минуту.\n"
            "Красная свеча - цена упала за эту минуту.\n"
            "Тонкая линия сверху/снизу свечи - это максимум и минимум цены за ту же минуту.\n"
            "\n"
            "Что такое EMA?\n"
            "\n"
            "EMA - это линия на графике, которая показывает среднюю цену за последние N свечей,"
            " плавно реагируя на изменения.\n"
            "\n"
            "EMA9 (синяя линия) - быстрая: следит за ценой последних 9 минут.\n"
            "EMA21 (оранжевая линия) - медленная: следит за ценой последних 21 минуты.\n"
            "\n"
            "Как использовать EMA9 и EMA21 при прогнозе:\n"
            "Если синяя линия выше оранжевой - чаще всего цена растет. Подумайте о LONG (покупка).\n"
            "Если синяя линия ниже оранжевой - чаще всего цена падает. Подумайте о SHORT (продажа).\n"
            "Если линии постоянно пересекаются - цена стоит на месте. Подумайте о HOLD (пауза).\n"
            "\n"
            "Важно: тренажер создан для обучения. Он не является финансовым советом.\n"
        )
        info_text.insert("1.0", info_content)
        info_text.tag_configure("center", justify="center")
        info_text.tag_add("center", "1.0", "end")
        info_text.config(state=tk.DISABLED)

        tk.Button(
            card,
            text="<- Назад в меню",
            font=("Segoe UI", 12),
            bg="#64748b",
            fg="#ffffff",
            activebackground="#475569",
            relief="flat",
            cursor="hand2",
            width=20,
            command=self._show_menu,
        ).pack(pady=(4, 18))

    def _start_game_from_menu(self):
        if not self._ensure_market_data_loaded():
            return
        self.scoreboard = ScoreBoard()
        self.scoreboard.save(self.score_path)
        self._show_game()

    def _ensure_market_data_loaded(self) -> bool:
        if self.data_loaded:
            return True
        try:
            csv_path = resolve_csv(self.base_dir, SYMBOL)
            self.candles = read_ohlcv_candles(csv_path)
            closes = [c.close for c in self.candles]
            self.ema_fast = ema(closes, EMA_FAST_PERIOD)
            self.ema_slow = ema(closes, EMA_SLOW_PERIOD)
            self.data_loaded = True
            return True
        except Exception as e:
            messagebox.showerror(
                "Нет данных для запуска",
                "Не удалось загрузить данные свечей.\n\n"
                f"{e}\n\n"
                "Сначала скачайте данные или положите CSV в папку data.",
            )
            return False

    def _show_menu(self):
        self.in_game = False
        self.waiting_for_answer = False
        self.chart_frame.grid_remove()
        self.score_frame.grid_remove()
        self.btn_frame.grid_remove()
        if self.info_frame is not None:
            self.info_frame.pack_forget()
        if self.menu_frame is not None:
            self.menu_frame.pack(fill=tk.BOTH, expand=True)

    def _show_info(self):
        self.in_game = False
        self.waiting_for_answer = False
        self.chart_frame.grid_remove()
        self.score_frame.grid_remove()
        self.btn_frame.grid_remove()
        if self.menu_frame is not None:
            self.menu_frame.pack_forget()
        if self.info_frame is not None:
            self.info_frame.pack(fill=tk.BOTH, expand=True)

    def _show_game(self):
        if self.menu_frame is not None:
            self.menu_frame.pack_forget()
        if self.info_frame is not None:
            self.info_frame.pack_forget()
        self.chart_frame.grid()
        self.score_frame.grid()
        self.btn_frame.grid()
        self.in_game = True
        self._new_round()

    def _score_label(self, text: str) -> tk.Label:
        lbl = tk.Label(
            self.score_frame,
            text=text,
            font=("Segoe UI", 12),
            bg="#252538",
            fg="#ccccee",
            anchor="w",
        )
        lbl.pack(anchor="w", padx=18, pady=2)
        return lbl

    # --- Обновление скоринга -------------------------------------------------

    def _update_score_ui(self):
        sb = self.scoreboard
        self.lbl_total.config(text=f"Раундов: {sb.total}")
        self.lbl_wins.config(text=f"Побед: {sb.wins}")
        self.lbl_losses.config(text=f"Поражений: {sb.losses}")
        self.lbl_draws.config(text=f"Ничьих: {sb.draws}")
        self.lbl_winrate.config(text=f"Winrate: {sb.winrate:.1f}%")
        streak_text = f"+{sb.streak}" if sb.streak > 0 else str(sb.streak)
        self.lbl_streak.config(text=f"Серия: {streak_text}")
        

        # История
        self.history_text.config(state=tk.NORMAL)
        self.history_text.delete("1.0", tk.END)
        for entry in reversed(sb.history[-15:]):
            icon = {"win": "✅", "loss": "❌", "draw": "➖"}.get(entry["result"], "?")
            line = f"{icon} {entry['answer']:5s} vs {entry['actual']:5s}  {entry['change_pct']:+.2f}%\n"
            self.history_text.insert(tk.END, line)
        self.history_text.config(state=tk.DISABLED)

    # --- Новый раунд ---------------------------------------------------------

    def _new_round(self):
        if not self.in_game:
            return
        if not self.data_loaded:
            return
        self.current_idx = choose_random_index(
            self.candles,
            LOOKBACK_BARS,
            REVERSAL_SCAN_BARS,
            self.warmup,
        )
        self.current_answer = None
        self.reversal_signal = None
        self.reversal_idx = None
        self.waiting_for_answer = True
        self.lbl_result.config(text="")

        # Включить кнопки
        for btn in (self.btn_long, self.btn_short, self.btn_hold):
            btn.config(state=tk.NORMAL)

        idx = self.current_idx
        current = self.candles[idx]
        self.lbl_info.config(
            text=f"Символ: {SYMBOL}\n"
                 f"Время: {format_ts(current.ts)}\n"
                 f"Цена: {current.close:.2f}\n"
                 f"Куда пойдет цена дальше?\n\n"
                 f"1 = LONG (покупка)\n"
                 f"2 = SHORT (продажа)\n"
                 f"3 = HOLD (пауза)"
        )

        self._draw_chart(show_future=False)
        self._update_score_ui()

    # --- Ответ пользователя --------------------------------------------------

    def _answer(self, choice: str):
        if not self.waiting_for_answer:
            return
        self.waiting_for_answer = False
        self.current_answer = choice

        # Отключить кнопки
        for btn in (self.btn_long, self.btn_short, self.btn_hold):
            btn.config(state=tk.DISABLED)

        idx = self.current_idx
        current = self.candles[idx]

        # Найти ближайший сильный разворот
        actual, rev_idx = find_reversal(
            self.candles,
            idx,
            REVERSAL_SCAN_BARS,
            REVERSAL_MIN_MOVE_PCT,
        )
        self.reversal_signal = actual
        self.reversal_idx = rev_idx

        # Цена на развороте
        rev_candle = self.candles[rev_idx]
        if actual == "long":
            rev_price = rev_candle.high
        elif actual == "short":
            rev_price = rev_candle.low
        else:
            rev_price = rev_candle.close
        change_pct = (rev_price / current.close - 1.0) if current.close > 0 else 0.0
        bars_to_rev = rev_idx - idx

        self.scoreboard.record(choice, actual, change_pct)
        self.scoreboard.save(self.score_path)

        # Результат
        if choice == actual:
            result_text = (
                f"✅ Верно!\n\nВаш ответ: {choice.upper()}\n"
                f"Правильно: {actual.upper()}\n"
                f"Разворот через {bars_to_rev} св.\n"
                f"Цена: {rev_price:.2f} ({change_pct*100:+.3f}%)"
            )
            color = "#22c55e"
        elif choice == "hold" or actual == "hold":
            result_text = (
                f"➖ Ничья\n\nВаш ответ: {choice.upper()}\n"
                f"Правильно: {actual.upper()}\n"
                f"Без сильного движения\n"
                f"Изменение: {change_pct*100:+.3f}%"
            )
            color = "#a0a0c0"
        else:
            result_text = (
                f"❌ Неверно\n\nВаш ответ: {choice.upper()}\n"
                f"Правильно: {actual.upper()}\n"
                f"Разворот через {bars_to_rev} св.\n"
                f"Цена: {rev_price:.2f} ({change_pct*100:+.3f}%)"
            )
            color = "#ef4444"

        self.lbl_result.config(text=result_text, fg=color)
        self._draw_chart(show_future=True)
        self._update_score_ui()

    # --- Рисование графика ---------------------------------------------------

    def _draw_chart(self, show_future: bool = False):
        idx = self.current_idx
        lookback = min(LOOKBACK_BARS, idx)
        history = self.candles[idx - lookback: idx + 1]  # включая текущую

        for ax in (self.ax_main, self.ax_ema):
            ax.clear()
            ax.set_facecolor("#2a2a3c")
            ax.tick_params(colors="#aaaaaa", labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#444466")

        n = len(history)

        # Панель 1: только свечи
        draw_candles_on_ax(self.ax_main, history)
        self.ax_main.scatter(
            [n - 1],
            [history[-1].close],
            color="#fbbf24",
            s=70,
            zorder=5,
            label="Точка прогноза",
            edgecolors="#ffffff",
            linewidths=1,
        )

        # Панель 2: свечи + EMA
        draw_candles_on_ax(self.ax_ema, history)
        ema_f_slice = self.ema_fast[idx - lookback: idx + 1]
        ema_s_slice = self.ema_slow[idx - lookback: idx + 1]
        xs = list(range(n))
        self.ax_ema.plot(xs, ema_f_slice, color="#38bdf8", linewidth=1.4, label=f"EMA {EMA_FAST_PERIOD}")
        self.ax_ema.plot(xs, ema_s_slice, color="#fb923c", linewidth=1.4, label=f"EMA {EMA_SLOW_PERIOD}")
        self.ax_ema.scatter(
            [n - 1],
            [history[-1].close],
            color="#fbbf24",
            s=70,
            zorder=5,
            edgecolors="#ffffff",
            linewidths=1,
        )

        if show_future and self.reversal_idx is not None:
            rev_idx = self.reversal_idx
            # Рисуем все свечи от точки входа до разворота
            future_candles = self.candles[idx + 1: rev_idx + 1]
            draw_candles_on_ax(self.ax_main, future_candles, start_x=n)
            draw_candles_on_ax(self.ax_ema, future_candles, start_x=n)

            rev_x = n + (rev_idx - idx) - 1  # позиция свечи разворота на графике
            rev_candle = self.candles[rev_idx]
            if self.reversal_signal == "long":
                rev_price = rev_candle.high
                marker_color = "#22c55e"
            elif self.reversal_signal == "short":
                rev_price = rev_candle.low
                marker_color = "#ef4444"
            else:
                rev_price = rev_candle.close
                marker_color = "#a0a0c0"

            for ax in (self.ax_main, self.ax_ema):
                # Вертикальная линия на точке прогноза
                ax.axvline(n - 1, color="#fbbf24", linestyle="--", linewidth=1.2, alpha=0.7)
                # Пунктир от точки прогноза к цене разворота
                ax.plot(
                    [n - 1, rev_x],
                    [history[-1].close, rev_price],
                    color=marker_color,
                    linestyle="--",
                    linewidth=1.4,
                    alpha=0.8,
                )
                # Маркер на точке разворота
                ax.scatter(
                    [rev_x],
                    [rev_price],
                    color=marker_color,
                    s=100,
                    zorder=6,
                    label=f"Разворот ({self.reversal_signal})",
                    edgecolors="#ffffff",
                    linewidths=1.2,
                    marker="D",
                )
                # Вертикальная линия на развороте
                ax.axvline(rev_x, color=marker_color, linestyle=":", linewidth=1.0, alpha=0.5)

            all_candles_shown = list(history) + list(future_candles)
            x_max = rev_x + 3
        else:
            all_candles_shown = list(history)
            x_max = n + 1

        # Подписи
        lows = [c.low for c in all_candles_shown]
        highs = [c.high for c in all_candles_shown]
        margin = (max(highs) - min(lows)) * 0.06
        for ax in (self.ax_main, self.ax_ema):
            ax.set_xlim(-0.8, x_max)
            ax.set_ylim(min(lows) - margin, max(highs) + margin)
            ax.grid(alpha=0.15, color="#666688")
            ax.legend(
                loc="upper left",
                fontsize=8,
                facecolor="#2a2a3c",
                edgecolor="#444466",
                labelcolor="#ccccee",
            )

        self.ax_main.set_title("Свечной график", fontsize=11, color="#e0e0ff", pad=8)
        self.ax_ema.set_title("Свечи + EMA", fontsize=11, color="#e0e0ff", pad=8)
        self.ax_ema.set_xlabel("Свечи", fontsize=9, color="#aaaacc")

        self.fig.tight_layout(pad=1.5)
        self.canvas.draw()


# --- Точка входа -------------------------------------------------------------

def main():
    root = tk.Tk()
    root.minsize(1100, 600)
    Fairy3App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
()