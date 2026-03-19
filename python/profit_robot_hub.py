from __future__ import annotations

import json
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from profit_market_data import (
    prepare_native_profit_feed,
    probe_dde,
    probe_excel_rtd,
    read_profit_export_state,
)
from profit_dll_adapter import inspect_profit_dll
from profit_superdom_ui import (
    ProfitUiClient,
    RelativePoint,
    SuperDomCalibration,
    discover_latest_profile,
    prepare_profit_settings,
)


APP_DIR = Path(__file__).resolve().parent
BASE_CONFIG = APP_DIR / "superdom_python_config.example.json"
WORK_CONFIG = APP_DIR / "superdom_python_config.json"
CALIBRATION_FILE = APP_DIR / "superdom_ui_calibration.json"
SAMPLE_FEED = APP_DIR / "superdom_sample_feed.jsonl"
BOT_SCRIPT = APP_DIR / "superdom_python_bot.py"
RUNTIME_LOG_FILE = APP_DIR / "profit_robot_hub_runtime.log"


@dataclass(slots=True)
class RobotProfile:
    key: str
    name: str
    mode: str
    short_desc: str
    long_desc: str
    how_it_works: list[str]
    preflight: list[str]
    risk_note: str
    config_overrides: dict[str, object] = field(default_factory=dict)


ROBOTS = [
    RobotProfile(
        key="proflix",
        name="PROFLIX",
        mode="live",
        short_desc="BOS com pivôs locais e ATR dinâmico, usando 1 contrato e 1 operação por vez.",
        long_desc=(
            "Este perfil replica a ideia central do código do Profit: detectar topo e fundo locais, esperar o "
            "rompimento de estrutura e posicionar uma ordem de reteste do nível rompido. A versão do hub mantém "
            "as proteções operacionais que você pediu: um contrato fixo, uma operação por vez e nenhum aumento de mão."
        ),
        how_it_works=[
            "Monta barras de 1 minuto a partir do feed nativo do Profit.",
            "Confirma pivôs locais com janela 5-5 e detecta BOS quando o preço rompe o último topo ou fundo confirmado.",
            "Após o BOS, deixa uma única ordem limite no nível de reteste do pivô rompido.",
            "Stop e alvo são calculados pelo ATR, com FatorStop 2.0 e FatorAlvo 2.0, como no código-base.",
            "Enquanto houver posição ou ordem pendente, o robô não cria outra entrada.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica de controles salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Estrat. do SuperDOM deve ficar em <Nenhuma>.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "O código original mistura comentários de continuação com uma implementação ambígua. Nesta versão eu preservei "
            "a lógica de pivô + BOS, mas tratei a entrada como reteste do nível rompido, que é a leitura operacional mais coerente."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "proflix",
            "contracts": 1,
            "poll_interval_ms": 150,
            "target_points": 20.0,
            "stop_points": 20.0,
            "breakeven_trigger": 10.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 20.0,
            "trailing_distance": 10.0,
            "time_stop_ms": 120000,
            "min_progress_points": 2.0,
            "min_signal_score": 7,
            "telemetry_interval_ms": 900,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": False,
                "liquidity_pull": False,
                "absorption_reversal": False,
                "momentum_breakout": False,
                "vwap_reversion": False,
            },
        },
    ),
    RobotProfile(
        key="microstructure_balanced",
        name="MICROSTRUCTURE BALANCED",
        mode="live",
        short_desc="DOM + agressao + VAP/VWAP em variante balanceada, com 1 contrato fixo e 1 operacao por vez.",
        long_desc=(
            "Este perfil traduz o relatorio de pesquisa de microestrutura para uma versao operacional dentro do Profit. "
            "Ele trata o DOM como gate de pressao, exige confirmacao por agressao e volume financeiro, e so entra quando "
            "o contexto de VAP/VWAP favorece aceitacao ou rejeicao no ponto. O foco e scalp curto com disciplina serial: "
            "um contrato fixo, uma operacao por vez, e nenhuma nova ordem enquanto a operacao atual estiver viva."
        ),
        how_it_works=[
            "Usa o topo do livro como proxy de desequilibrio e exige alinhamento com agressao e fluxo financeiro.",
            "Trabalha com contexto de POC/VWAP e vazios de volume para separar reversao curta de aceitacao/continuidade.",
            "Opera em modo serial a mercado, para evitar as fragilidades recentes de ordem limite no layout atual.",
            "Mantem 1 contrato fixo e so libera nova entrada depois que a operacao anterior terminou.",
            "Durante a operacao, a unica acao permitida pelo robo e zerar/proteger a posicao.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica de controles salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Estrat. do SuperDOM deve ficar em <Nenhuma>.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "O relatorio aponta que DOM puro e fragil. Por isso este robo combina desequilibrio, agressao e VAP. "
            "Mesmo assim, precisa de replay e simulacao; nao existe garantia de acerto."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "microstructure_balanced",
            "contracts": 1,
            "poll_interval_ms": 140,
            "target_points": 25.0,
            "stop_points": 20.0,
            "breakeven_trigger": 10.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 18.0,
            "trailing_distance": 10.0,
            "time_stop_ms": 5500,
            "min_progress_points": 2.0,
            "min_signal_score": 6,
            "telemetry_interval_ms": 800,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": True,
                "liquidity_pull": True,
                "absorption_reversal": True,
                "momentum_breakout": False,
                "vwap_reversion": True,
            },
        },
    ),
    RobotProfile(
        key="simons_flow",
        name="SIMONS FLOW",
        mode="live",
        short_desc="Scalp quantitativo de microestrutura com ensemble de volume, agressao, VWAP/POC e book.",
        long_desc=(
            "Este perfil foi criado na linha publica mais proxima do que se conhece sobre Jim Simons: nada de setup magico, "
            "e sim varios sinais pequenos combinados com disciplina serial. Ele usa volume financeiro, agressao, desequilibrio "
            "do topo, proximidade de VWAP/POC e reversao curta para fazer scalps no SuperDOM sem empilhar ordens."
        ),
        how_it_works=[
            "Combina varios micro-sinais do feed nativo do Profit em vez de depender de um gatilho unico.",
            "Filtra perseguicao de preco: compra quando o fluxo melhora em zona baixa e vende quando enfraquece em zona alta.",
            "Usa RTD do Profit para ler melhor oferta, melhor demanda, volume financeiro, tape e contexto de VWAP/POC.",
            "Opera de forma serial: 1 posicao por vez, com entrada a mercado e saida protegida por break-even e trailing.",
            "Neutraliza o proprio SuperDOM antes do play para evitar estrategia interna do Profit interferindo nas ordens.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Estrat. do SuperDOM deve ficar em <Nenhuma>.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "Nao existe formula secreta do Jim Simons em publico. Este robo e inspirado no processo quantitativo divulgado: "
            "muitos sinais pequenos, filtragem estatistica e disciplina. Ainda precisa de replay e simulacao antes de uso real."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "simons_flow",
            "poll_interval_ms": 120,
            "target_points": 25.0,
            "stop_points": 20.0,
            "breakeven_trigger": 8.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 16.0,
            "trailing_distance": 8.0,
            "time_stop_ms": 5200,
            "min_progress_points": 2.0,
            "min_signal_score": 5,
            "telemetry_interval_ms": 650,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": True,
                "liquidity_pull": True,
                "absorption_reversal": True,
                "momentum_breakout": False,
                "vwap_reversion": True,
            },
        },
    ),
    RobotProfile(
        key="dom_bot",
        name="DOM BOT",
        mode="live",
        short_desc="Scalp serial nativo por liquidez no topo do livro, sem OCR e sem empilhar ordem.",
        long_desc=(
            "Este perfil agora usa apenas os dados nativos do Profit em tempo real. Ele acompanha liquidez no topo do livro, "
            "fluxo financeiro, spread e repeticao de defesa no bid ou no ask para fazer scalp a mercado. O foco aqui e robustez "
            "operacional: 1 posicao por vez, sem OCR, sem empilhar ordens e sem aumentar mao."
        ),
        how_it_works=[
            "Usa RTD/DDE do Profit para ler melhor oferta, melhor demanda, tamanho no topo e fluxo financeiro.",
            "Procura picos de liquidez no bid ou no ask comparados com a media recente.",
            "Abre a posicao a mercado e trava o SuperDOM em Somente Reduzir logo depois da entrada.",
            "Nunca cria ordem nova se ja existir operacao aberta no proprio robo.",
            "Sai por alvo, stop, break-even e trailing, sempre de forma serial.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica de controles salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "O stop de 300 pontos e apenas o hard stop de emergencia. A ideia e buscar scalp curto de 20 a 50 pontos "
            "e proteger cedo no zero para evitar que o trade bom volte contra."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "dom_bot",
            "poll_interval_ms": 120,
            "target_points": 30.0,
            "stop_points": 300.0,
            "breakeven_trigger": 10.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 20.0,
            "trailing_distance": 10.0,
            "time_stop_ms": 4800,
            "min_progress_points": 2.0,
            "min_signal_score": 4,
            "telemetry_interval_ms": 700,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": True,
                "liquidity_pull": True,
                "absorption_reversal": True,
                "momentum_breakout": True,
                "vwap_reversion": True,
            },
        },
    ),
    RobotProfile(
        key="bot_opus",
        name="BOT OPUS",
        mode="live",
        short_desc="Copia mais agressiva do DOM BOT, com gatilho mais flexivel para entrar mais vezes.",
        long_desc=(
            "Este perfil e uma copia do DOM BOT, mas com thresholds mais soltos para reconhecer picos de liquidez "
            "e dominancia no topo com mais facilidade. O objetivo e destravar entradas que o DOM BOT filtra demais, "
            "mantendo a mesma regra operacional de 1 posicao por vez e sem aumento de mao."
        ),
        how_it_works=[
            "Usa a mesma infraestrutura nativa do DOM BOT, sem OCR e sem ladder visual.",
            "Aceita picos menores de liquidez no bid ou ask comparados com a media recente.",
            "Confirma com menos repeticoes para entrar mais cedo.",
            "Continua operando de forma serial: 1 posicao por vez, com Somente Reduzir depois da entrada.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica de controles salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "Por ser mais flexivel, o BOT OPUS tende a entrar mais. Entao ele precisa ainda mais de teste em simulacao "
            "antes de qualquer uso real."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "bot_opus",
            "poll_interval_ms": 100,
            "target_points": 20.0,
            "stop_points": 300.0,
            "breakeven_trigger": 6.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 12.0,
            "trailing_distance": 6.0,
            "time_stop_ms": 4200,
            "min_progress_points": 1.0,
            "min_signal_score": 4,
            "telemetry_interval_ms": 600,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": True,
                "liquidity_pull": True,
                "absorption_reversal": True,
                "momentum_breakout": True,
                "vwap_reversion": True,
            },
        },
    ),
    RobotProfile(
        key="opus_market",
        name="OPUS MARKET",
        mode="live",
        short_desc="Copia do BOT OPUS com foco em entrada a mercado no ponto de oportunidade.",
        long_desc=(
            "Este perfil replica o BOT OPUS, mas foi separado para uso especifico com entrada a mercado quando o sinal "
            "ja estiver pronto. A ideia e manter a mesma leitura flexivel e serial do OPUS, sem empilhar contratos, "
            "mas permitir um teste dedicado do comportamento market."
        ),
        how_it_works=[
            "Usa a mesma leitura nativa do Profit em tempo real do BOT OPUS.",
            "Mantem a mesma gestao serial: 1 operacao por vez, sem aumentar mao.",
            "Ao detectar o ponto de entrada valido, envia a ordem a mercado.",
            "Depois da entrada, volta o SuperDOM para Somente Reduzir e so libera nova operacao depois do encerramento.",
        ],
        preflight=[
            "SuperDOM visivel no layout usado.",
            "Calibracao automatica de controles salva para o monitor atual.",
            "RTD valido no diagnostico.",
            "Comecar em simulacao antes de qualquer uso real.",
        ],
        risk_note=(
            "Como entra a mercado, o OPUS MARKET pode sofrer mais slippage que o BOT OPUS em momentos de aceleracao."
        ),
        config_overrides={
            "dry_run": False,
            "engine_profile": "opus_market",
            "poll_interval_ms": 100,
            "target_points": 20.0,
            "stop_points": 300.0,
            "breakeven_trigger": 6.0,
            "breakeven_offset": 0.0,
            "trailing_trigger": 12.0,
            "trailing_distance": 6.0,
            "time_stop_ms": 4200,
            "min_progress_points": 1.0,
            "min_signal_score": 4,
            "telemetry_interval_ms": 600,
            "max_daily_loss": -9999.0,
            "max_consecutive_losses": 999,
            "strategy_toggles": {
                "dom_imbalance": True,
                "liquidity_pull": True,
                "absorption_reversal": True,
                "momentum_breakout": True,
                "vwap_reversion": True,
            },
        },
    ),
]

DEFAULT_ROBOT_KEY = "proflix"
DEFAULT_ROBOT_INDEX = next((index for index, robot in enumerate(ROBOTS) if robot.key == DEFAULT_ROBOT_KEY), 0)


class RobotHubApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Profit Robot Hub")
        self.root.geometry("836x538")
        self.root.minsize(836, 538)
        self._topmost_enabled = True
        self._set_topmost(self.root)

        self.robot_by_key = {robot.key: robot for robot in ROBOTS}
        self.selected_robot_key = tk.StringVar(value=DEFAULT_ROBOT_KEY)
        self.status_text = tk.StringVar(value="Pronto para diagnosticar o ambiente.")
        self.env_summary = tk.StringVar(value="Ambiente ainda nao verificado.")
        self.banner_text = tk.StringVar(value="Comece clicando em Diagnosticar. O hub vai te dizer se o robo esta pronto ou nao.")
        self.runtime_state = tk.StringVar(value="Parado")
        self.runtime_source = tk.StringVar(value="Fonte: n/d")
        self.runtime_signal = tk.StringVar(value="Sinal: aguardando")
        self.runtime_position = tk.StringVar(value="Posicao: flat")
        self.runtime_price = tk.StringVar(value="Preco: n/d")

        self.asset_var = tk.StringVar()
        self.contracts_var = tk.StringVar()
        self.poll_var = tk.StringVar()
        self.target_var = tk.StringVar()
        self.stop_var = tk.StringVar()
        self.breakeven_var = tk.StringVar()
        self.breakeven_offset_var = tk.StringVar()
        self.trailing_trigger_var = tk.StringVar()
        self.trailing_distance_var = tk.StringVar()
        self.time_stop_var = tk.StringVar()
        self.progress_var = tk.StringVar()
        self.daily_loss_var = tk.StringVar()
        self.losses_var = tk.StringVar()
        self.score_var = tk.StringVar()
        self.telemetry_var = tk.StringVar()
        self.dry_run_var = tk.BooleanVar(value=True)
        self.strategy_vars = {
            "dom_imbalance": tk.BooleanVar(value=True),
            "liquidity_pull": tk.BooleanVar(value=True),
            "absorption_reversal": tk.BooleanVar(value=True),
            "momentum_breakout": tk.BooleanVar(value=True),
            "vwap_reversion": tk.BooleanVar(value=True),
        }

        self.running_process: Optional[subprocess.Popen[str]] = None
        self.output_queue: queue.Queue[str] = queue.Queue()
        self.reader_thread: Optional[threading.Thread] = None
        self.runtime_config_path: Optional[Path] = None
        self.last_diagnosis: Optional[dict[str, object]] = None
        self.stop_requested = False
        self.config_window: Optional[tk.Toplevel] = None
        self._banner_colors = {
            "neutral": {"banner_bg": "#1f2937", "banner_fg": "#f9fafb", "shell_bg": "#111827"},
            "info": {"banner_bg": "#1d4ed8", "banner_fg": "#eff6ff", "shell_bg": "#dbeafe"},
            "ok": {"banner_bg": "#166534", "banner_fg": "#ecfdf5", "shell_bg": "#dcfce7"},
            "warn": {"banner_bg": "#92400e", "banner_fg": "#fffbeb", "shell_bg": "#fef3c7"},
            "error": {"banner_bg": "#991b1b", "banner_fg": "#fef2f2", "shell_bg": "#fee2e2"},
        }

        self._ensure_log_file()
        self._ensure_work_config()
        self._build_ui()
        self._load_form_from_config()
        self._update_robot_details()
        self.root.after(120, self._flush_output_queue)
        self.root.after(1200, self._maintain_topmost)
        self.root.after(500, self.run_diagnosis)

    def _ensure_work_config(self) -> None:
        if not WORK_CONFIG.exists():
            shutil.copyfile(BASE_CONFIG, WORK_CONFIG)

    def _ensure_log_file(self) -> None:
        if not RUNTIME_LOG_FILE.exists():
            RUNTIME_LOG_FILE.write_text("", encoding="utf-8")

    def _set_topmost(self, window: tk.Misc) -> None:
        try:
            window.wm_attributes("-topmost", True)
            window.lift()
        except tk.TclError:
            return

    def _maintain_topmost(self) -> None:
        if self._topmost_enabled:
            self._set_topmost(self.root)
            if self.config_window is not None and self.config_window.winfo_exists():
                self._set_topmost(self.config_window)
        self.root.after(1200, self._maintain_topmost)

    def _set_banner(self, message: str, level: str = "neutral") -> None:
        palette = self._banner_colors.get(level, self._banner_colors["neutral"])
        text_fg = "#f9fafb" if level == "neutral" else "#111827"
        self.banner_text.set(message)
        self.banner_label.configure(bg=palette["banner_bg"], fg=palette["banner_fg"])
        shell_bg = palette["shell_bg"]
        self.root.configure(bg=shell_bg)
        if hasattr(self, "main_shell"):
            self.main_shell.configure(bg=shell_bg)
        for name in [
            "header_frame",
            "status_strip",
            "action_tab",
            "logs_tab",
            "robots_tab",
            "robot_details_container",
        ]:
            widget = getattr(self, name, None)
            if widget is not None:
                widget.configure(bg=shell_bg)
        for name in [
            "compact_status_label",
            "runtime_state_label",
            "env_summary_label",
            "robot_title",
            "robot_short_desc",
            "robot_risk",
        ]:
            widget = getattr(self, name, None)
            if widget is not None:
                kwargs = {"bg": shell_bg}
                if name != "robot_risk":
                    kwargs["fg"] = text_fg
                widget.configure(**kwargs)

    def _build_ui(self) -> None:
        self.root.configure(bg="#111827")
        self.main_shell = tk.Frame(self.root, bg="#111827")
        self.main_shell.pack(fill="both", expand=True)

        self.header_frame = tk.Frame(self.main_shell, bg="#111827")
        self.header_frame.pack(fill="x", padx=4, pady=(4, 2))

        self.banner_label = tk.Label(
            self.header_frame,
            textvariable=self.banner_text,
            bg="#1f2937",
            fg="#f9fafb",
            font=("Segoe UI", 9, "bold"),
            justify="left",
            anchor="w",
            padx=8,
            pady=6,
            wraplength=320,
        )
        self.banner_label.pack(fill="x")

        self.status_strip = tk.Frame(self.main_shell, bg="#111827")
        self.status_strip.pack(fill="x", padx=6, pady=(0, 2))

        self.compact_status_label = tk.Label(
            self.status_strip,
            textvariable=self.status_text,
            bg="#111827",
            fg="#111827",
            anchor="w",
            justify="left",
            font=("Segoe UI", 8),
        )
        self.compact_status_label.pack(fill="x")

        self.monitor_tabs = ttk.Notebook(self.main_shell)
        self.monitor_tabs.pack(fill="both", expand=True, padx=4, pady=(0, 4))

        self.action_tab = tk.Frame(self.monitor_tabs, bg="#111827")
        self.logs_tab = tk.Frame(self.monitor_tabs, bg="#111827")
        self.robots_tab = tk.Frame(self.monitor_tabs, bg="#111827")

        self.monitor_tabs.add(self.action_tab, text="Acoes")
        self.monitor_tabs.add(self.logs_tab, text="Logs")
        self.monitor_tabs.add(self.robots_tab, text="Robos")

        actions_grid = tk.Frame(self.action_tab, bg="#111827")
        actions_grid.pack(fill="x", padx=4, pady=(4, 2))
        for idx in range(3):
            actions_grid.grid_columnconfigure(idx, weight=1)

        ttk.Button(actions_grid, text="Diagnosticar", command=self.run_diagnosis).grid(row=0, column=0, sticky="ew", padx=(0, 3), pady=(0, 4))
        ttk.Button(actions_grid, text="Calibrar DOM", command=self.run_calibration).grid(row=0, column=1, sticky="ew", padx=3, pady=(0, 4))
        ttk.Button(actions_grid, text="Iniciar", command=self.play_selected_robot).grid(row=0, column=2, sticky="ew", padx=(3, 0), pady=(0, 4))
        ttk.Button(actions_grid, text="Parar", command=self.stop_running_robot).grid(row=1, column=0, sticky="ew", padx=(0, 3))
        ttk.Button(actions_grid, text="Configuracao", command=self.open_config_window).grid(row=1, column=1, columnspan=2, sticky="ew", padx=(3, 0))

        self.runtime_state_label = tk.Label(
            self.action_tab,
            textvariable=self.runtime_state,
            bg="#111827",
            fg="#f9fafb",
            anchor="w",
            justify="left",
            font=("Segoe UI", 8, "bold"),
        )
        self.runtime_state_label.pack(fill="x", padx=6, pady=(0, 1))
        self.env_summary_label = tk.Label(
            self.action_tab,
            textvariable=self.env_summary,
            bg="#111827",
            fg="#f9fafb",
            anchor="w",
            justify="left",
            wraplength=320,
            font=("Segoe UI", 7),
        )
        self.env_summary_label.pack(fill="x", padx=6)

        entries_frame = ttk.LabelFrame(self.action_tab, text="Entradas do Robo")
        entries_frame.pack(fill="both", expand=True, padx=6, pady=(4, 4))
        self.entries_table = ttk.Treeview(
            entries_frame,
            columns=("hora", "estrategia", "lado", "preco"),
            show="headings",
            height=7,
        )
        self.entries_table.heading("hora", text="Hora")
        self.entries_table.heading("estrategia", text="Estrategia")
        self.entries_table.heading("lado", text="Lado")
        self.entries_table.heading("preco", text="Preco")
        self.entries_table.column("hora", width=72, anchor="center")
        self.entries_table.column("estrategia", width=165, anchor="w")
        self.entries_table.column("lado", width=60, anchor="center")
        self.entries_table.column("preco", width=80, anchor="e")
        entries_scroll = ttk.Scrollbar(entries_frame, orient="vertical", command=self.entries_table.yview)
        self.entries_table.configure(yscrollcommand=entries_scroll.set)
        self.entries_table.pack(side="left", fill="both", expand=True)
        entries_scroll.pack(side="right", fill="y")

        log_actions = tk.Frame(self.logs_tab, bg="#111827")
        log_actions.pack(fill="x", padx=4, pady=(4, 2))
        log_actions.grid_columnconfigure(0, weight=1)
        log_actions.grid_columnconfigure(1, weight=1)
        log_actions.grid_columnconfigure(2, weight=1)
        ttk.Button(log_actions, text="Teste", command=self.run_demo_log).grid(row=0, column=0, sticky="ew", padx=(0, 3))
        ttk.Button(log_actions, text="Abrir", command=self.open_runtime_log).grid(row=0, column=1, sticky="ew", padx=3)
        ttk.Button(log_actions, text="Limpar", command=self.clear_log_view).grid(row=0, column=2, sticky="ew", padx=(3, 0))

        self.log_text = ScrolledText(
            self.logs_tab,
            wrap="word",
            font=("Consolas", 8),
            background="#0f172a",
            foreground="#e2e8f0",
            insertbackground="#e2e8f0",
            padx=6,
            pady=6,
            height=6,
        )
        self.log_text.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.log_text.tag_configure("info", foreground="#cbd5e1")
        self.log_text.tag_configure("ok", foreground="#86efac")
        self.log_text.tag_configure("warn", foreground="#fde68a")
        self.log_text.tag_configure("error", foreground="#fca5a5")
        self.log_text.tag_configure("entry", foreground="#67e8f9")
        self.log_text.tag_configure("exit", foreground="#f9a8d4")
        self.log_text.tag_configure("status", foreground="#93c5fd")
        self.log_text.tag_configure("boot", foreground="#d8b4fe")

        robots_top = tk.Frame(self.robots_tab, bg="#111827")
        robots_top.pack(fill="both", expand=True, padx=4, pady=(4, 4))
        robots_top.pack_propagate(False)

        self.robot_list = tk.Listbox(robots_top, height=6, exportselection=False, font=("Segoe UI", 8))
        self.robot_list.pack(fill="x")
        for robot in ROBOTS:
            self.robot_list.insert(tk.END, robot.name)
        self.robot_list.selection_set(DEFAULT_ROBOT_INDEX)
        self.robot_list.bind("<<ListboxSelect>>", self._on_robot_select)

        self.robot_details_container = tk.Frame(robots_top, bg="#111827")
        self.robot_details_container.pack(fill="both", expand=True, pady=(4, 0))
        self.robot_title = tk.Label(
            self.robot_details_container,
            text="",
            bg="#111827",
            fg="#f9fafb",
            anchor="w",
            justify="left",
            font=("Segoe UI", 8, "bold"),
        )
        self.robot_title.pack(fill="x")
        self.robot_short_desc = tk.Label(
            self.robot_details_container,
            text="",
            bg="#111827",
            fg="#f9fafb",
            anchor="w",
            justify="left",
            wraplength=310,
            font=("Segoe UI", 7),
        )
        self.robot_short_desc.pack(fill="x", pady=(2, 2))
        self.robot_details_text = ScrolledText(self.robot_details_container, wrap="word", font=("Segoe UI", 7), height=4)
        self.robot_details_text.pack(fill="both", expand=True)
        self.robot_details_text.configure(state="disabled")
        self.robot_risk = tk.Label(
            self.robot_details_container,
            text="",
            bg="#111827",
            fg="#7a1c1c",
            anchor="w",
            justify="left",
            wraplength=310,
            font=("Segoe UI", 7),
        )
        self.robot_risk.pack(fill="x", pady=(2, 0))

        self._append_log("Hub iniciado. Use Diagnosticar para conferir o ambiente.")
        self._set_banner("BOT OPUS pronto. Clique em Diagnosticar.", "info")

    def _build_config_form(self, parent: ttk.LabelFrame) -> None:
        parent.columnconfigure(1, weight=1)
        parent.columnconfigure(3, weight=1)
        fields = [
            ("Ativo", self.asset_var),
            ("Contratos", self.contracts_var),
            ("Poll (ms)", self.poll_var),
            ("Target (pts)", self.target_var),
            ("Stop (pts)", self.stop_var),
            ("Breakeven trigger", self.breakeven_var),
            ("Breakeven offset", self.breakeven_offset_var),
            ("Trailing trigger", self.trailing_trigger_var),
            ("Trailing distance", self.trailing_distance_var),
            ("Time stop (ms)", self.time_stop_var),
            ("Min progress", self.progress_var),
            ("Max daily loss", self.daily_loss_var),
            ("Max losses seguidas", self.losses_var),
            ("Min signal score", self.score_var),
            ("Telemetria (ms)", self.telemetry_var),
        ]
        for index, (label, variable) in enumerate(fields):
            row = index // 2
            offset = 0 if index % 2 == 0 else 2
            ttk.Label(parent, text=label).grid(row=row, column=offset, sticky="w", pady=4, padx=(0, 10))
            ttk.Entry(parent, textvariable=variable, width=18).grid(row=row, column=offset + 1, sticky="ew", pady=4)

        ttk.Checkbutton(parent, text="Dry run salvo no config", variable=self.dry_run_var).grid(
            row=(len(fields) + 1) // 2, column=0, columnspan=4, sticky="w", pady=(12, 0)
        )
        strategy_box = ttk.LabelFrame(parent, text="Estrategias Ativas", padding=8)
        strategy_box.grid(row=((len(fields) + 1) // 2) + 1, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        for idx in range(3):
            strategy_box.columnconfigure(idx, weight=1)
        labels = [
            ("DOM imbalance", "dom_imbalance"),
            ("Liquidity pull", "liquidity_pull"),
            ("Absorption reversal", "absorption_reversal"),
            ("Momentum breakout", "momentum_breakout"),
            ("VWAP reversion", "vwap_reversion"),
        ]
        for index, (label, key) in enumerate(labels):
            ttk.Checkbutton(strategy_box, text=label, variable=self.strategy_vars[key]).grid(
                row=index // 2,
                column=index % 2,
                sticky="w",
                padx=(0, 12),
                pady=2,
            )
        help_text = ttk.Label(
            parent,
            text=(
                "Descricao rapida da config:\n"
                "Ativo e o ticker que o bot vai observar.\n"
                "Target, stop e breakeven sao em pontos.\n"
                "Poll define a frequencia da leitura do fluxo.\n"
                "Telemetria define de quanto em quanto tempo o bot explica o que esta vendo.\n"
                "No Play Completo o hub cria uma configuracao temporaria com o modo do robo selecionado."
            ),
            justify="left",
            wraplength=470,
        )
        help_text.grid(row=((len(fields) + 1) // 2) + 2, column=0, columnspan=4, sticky="ew", pady=(12, 0))

    def _selected_robot(self) -> RobotProfile:
        selection = self.robot_list.curselection()
        index = selection[0] if selection else DEFAULT_ROBOT_INDEX
        return ROBOTS[index]

    def _on_robot_select(self, _event=None) -> None:
        self._apply_form_payload(self._merged_payload_for_robot(self._selected_robot()))
        self._update_robot_details()

    def _update_robot_details(self) -> None:
        robot = self._selected_robot()
        self.selected_robot_key.set(robot.key)
        self.robot_title.configure(text=robot.name)
        self.robot_short_desc.configure(text=robot.short_desc)
        details = robot.long_desc + "\n\nComo funciona:\n" + "\n".join(f"- {line}" for line in robot.how_it_works)
        details += "\n\nAntes do Play:\n" + "\n".join(f"- {line}" for line in robot.preflight)
        self.robot_details_text.configure(state="normal")
        self.robot_details_text.delete("1.0", "end")
        self.robot_details_text.insert("1.0", details)
        self.robot_details_text.configure(state="disabled")
        self.robot_risk.configure(text=f"Risco e observacao: {robot.risk_note}")

    def _apply_form_payload(self, payload: dict[str, object]) -> None:
        self.asset_var.set(str(payload.get("asset", "WINJ26")))
        self.contracts_var.set(str(payload.get("contracts", 1)))
        self.poll_var.set(str(payload.get("poll_interval_ms", 250)))
        self.target_var.set(str(payload.get("target_points", 25)))
        self.stop_var.set(str(payload.get("stop_points", 20)))
        self.breakeven_var.set(str(payload.get("breakeven_trigger", 12)))
        self.breakeven_offset_var.set(str(payload.get("breakeven_offset", 2)))
        self.trailing_trigger_var.set(str(payload.get("trailing_trigger", 18)))
        self.trailing_distance_var.set(str(payload.get("trailing_distance", 8)))
        self.time_stop_var.set(str(payload.get("time_stop_ms", 4000)))
        self.progress_var.set(str(payload.get("min_progress_points", 6)))
        self.daily_loss_var.set(str(payload.get("max_daily_loss", -150)))
        self.losses_var.set(str(payload.get("max_consecutive_losses", 3)))
        self.score_var.set(str(payload.get("min_signal_score", 5)))
        self.telemetry_var.set(str(payload.get("telemetry_interval_ms", 1500)))
        self.dry_run_var.set(bool(payload.get("dry_run", True)))
        strategy_toggles = dict(
            payload.get(
                "strategy_toggles",
                {
                    "dom_imbalance": True,
                    "liquidity_pull": True,
                    "absorption_reversal": True,
                    "momentum_breakout": True,
                    "vwap_reversion": True,
                },
            )
        )
        for key, variable in self.strategy_vars.items():
            variable.set(bool(strategy_toggles.get(key, True)))

    def _merged_payload_for_robot(self, robot: RobotProfile) -> dict[str, object]:
        payload = json.loads(WORK_CONFIG.read_text(encoding="utf-8"))
        payload.update(robot.config_overrides)
        return payload

    def _load_form_from_config(self) -> None:
        self._apply_form_payload(self._merged_payload_for_robot(self._selected_robot()))

    def _payload_from_form(self) -> dict[str, object]:
        payload = json.loads(WORK_CONFIG.read_text(encoding="utf-8"))
        payload["asset"] = self.asset_var.get().strip().upper()
        payload["contracts"] = int(self.contracts_var.get().strip())
        payload["poll_interval_ms"] = int(self.poll_var.get().strip())
        payload["target_points"] = float(self.target_var.get().strip())
        payload["stop_points"] = float(self.stop_var.get().strip())
        payload["breakeven_trigger"] = float(self.breakeven_var.get().strip())
        payload["breakeven_offset"] = float(self.breakeven_offset_var.get().strip())
        payload["trailing_trigger"] = float(self.trailing_trigger_var.get().strip())
        payload["trailing_distance"] = float(self.trailing_distance_var.get().strip())
        payload["time_stop_ms"] = int(self.time_stop_var.get().strip())
        payload["min_progress_points"] = float(self.progress_var.get().strip())
        payload["max_daily_loss"] = float(self.daily_loss_var.get().strip())
        payload["max_consecutive_losses"] = int(self.losses_var.get().strip())
        payload["min_signal_score"] = int(self.score_var.get().strip())
        payload["telemetry_interval_ms"] = int(self.telemetry_var.get().strip())
        payload["dry_run"] = bool(self.dry_run_var.get())
        payload["strategy_toggles"] = {key: bool(variable.get()) for key, variable in self.strategy_vars.items()}
        payload["calibration_file"] = str(CALIBRATION_FILE)
        payload["engine_profile"] = str(payload.get("engine_profile", "balanced"))
        payload["execution_backend"] = str(payload.get("execution_backend", "dll")).strip().lower()
        if payload["execution_backend"] == "dll":
            payload["contracts"] = 1
        priority = [
            item for item in list(payload.get("source_priority", ["rtd_excel", "dde"])) if item in {"dde", "rtd_excel"}
        ]
        if "rtd_excel" not in priority:
            priority.insert(0, "rtd_excel")
        if "dde" not in priority:
            priority.append("dde")
        payload["source_priority"] = priority
        return payload

    def save_form_to_config(self) -> bool:
        try:
            payload = self._payload_from_form()
        except Exception as exc:
            messagebox.showerror("Config invalida", f"Nao consegui salvar a configuracao:\n{exc}")
            return False
        WORK_CONFIG.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        if self.runtime_config_path is not None and self.runtime_config_path.exists():
            try:
                runtime_payload = json.loads(self.runtime_config_path.read_text(encoding="utf-8"))
                runtime_payload.update(
                    {
                        "target_points": payload["target_points"],
                        "stop_points": payload["stop_points"],
                        "breakeven_trigger": payload["breakeven_trigger"],
                        "breakeven_offset": payload["breakeven_offset"],
                        "trailing_trigger": payload["trailing_trigger"],
                        "trailing_distance": payload["trailing_distance"],
                        "time_stop_ms": payload["time_stop_ms"],
                        "min_progress_points": payload["min_progress_points"],
                        "max_daily_loss": payload["max_daily_loss"],
                        "max_consecutive_losses": payload["max_consecutive_losses"],
                        "min_signal_score": payload["min_signal_score"],
                        "telemetry_interval_ms": payload["telemetry_interval_ms"],
                        "strategy_toggles": payload["strategy_toggles"],
                    }
                )
                self.runtime_config_path.write_text(json.dumps(runtime_payload, indent=2, ensure_ascii=True), encoding="utf-8")
                if self.running_process is not None:
                    self._append_log("Configuracao runtime atualizada no robo em execucao.", tag="ok")
            except Exception as exc:
                self._append_log(f"Falha ao atualizar runtime em execucao: {type(exc).__name__}: {exc}", tag="warn")
        self._append_log(f"Configuracao salva em {WORK_CONFIG}")
        self.status_text.set("Configuracao salva.")
        return True

    def open_config_window(self) -> None:
        if self.config_window is not None and self.config_window.winfo_exists():
            self.config_window.deiconify()
            self._set_topmost(self.config_window)
            self.config_window.lift()
            self.config_window.focus_force()
            return

        self.config_window = tk.Toplevel(self.root)
        self.config_window.title("Configuracao do robo")
        self.config_window.geometry("640x520")
        self.config_window.transient(self.root)
        self._set_topmost(self.config_window)
        self.config_window.protocol("WM_DELETE_WINDOW", self.config_window.destroy)

        shell = ttk.Frame(self.config_window, padding=12)
        shell.pack(fill="both", expand=True)

        card = ttk.LabelFrame(shell, text="Parametros", padding=12)
        card.pack(fill="both", expand=True)
        self._build_config_form(card)

        actions = ttk.Frame(shell)
        actions.pack(fill="x", pady=(10, 0))
        for idx in range(3):
            actions.columnconfigure(idx, weight=1)
        ttk.Button(actions, text="Salvar", command=self.save_form_to_config).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(actions, text="Preparar Profit", command=self.run_prepare).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(actions, text="Fechar", command=self.config_window.destroy).grid(row=0, column=2, sticky="ew", padx=(6, 0))

    def open_project_folder(self) -> None:
        subprocess.Popen(["explorer", str(APP_DIR)])

    def open_runtime_log(self) -> None:
        subprocess.Popen(["explorer", str(RUNTIME_LOG_FILE)])

    def clear_log_view(self) -> None:
        self.log_text.delete("1.0", "end")
        self._append_log("Tela de logs limpa. O arquivo em disco foi mantido.")

    def show_help_dialog(self) -> None:
        messagebox.showinfo(
            "Ajuda Rapida",
            (
                "Como usar:\n"
                "1. Clique em '1. Diagnosticar'.\n"
                "2. Veja se o Feed Nativo aparece configurado e se RTD ou DDE ficam ok.\n"
                "3. Clique em '4. Iniciar Robo'.\n\n"
                "Como saber se esta funcionando:\n"
                "- 'Inicializando robo...' = comecou.\n"
                "- 'Fonte conectada...' = ligou a leitura.\n"
                "- 'Monitorando fluxo' = esta rodando e lendo o mercado.\n"
                "- 'Operacao aberta' = entrou no trade.\n"
                "- 'Operacao encerrada' = saiu do trade.\n\n"
                "Se quiser testar a tela sem operar, clique em 'Testar Painel'."
            ),
        )

    def run_demo_log(self) -> None:
        self.monitor_tabs.select(1)
        demo_lines = [
            json.dumps({"kind": "boot", "message": "Exemplo: o robo iniciou."}, ensure_ascii=True),
            json.dumps(
                {
                    "kind": "data_source",
                    "probe": {
                        "source": "rtd_excel",
                        "details": {
                            "hint": "Exemplo de fonte nativa conectada.",
                            "last_price": 183555.0,
                            "bid_price": 183550.0,
                            "ask_price": 183560.0,
                        },
                    },
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "status",
                    "source": "rtd_excel",
                    "engine_profile": "dom_bot",
                    "leading_side": "buy",
                    "leading_score": 5,
                    "buy_score": 5,
                    "sell_score": 1,
                    "buy_reasons": ["macro_alta", "book_persistente", "fluxo_scalper"],
                    "sell_reasons": ["sem_esticar"],
                    "delta_1s": 220,
                    "tape_qty": 340,
                    "top_imbalance": 0.18,
                    "avg_top_imbalance": 0.12,
                    "flow_scalp_buy": True,
                    "flow_scalp_sell": False,
                    "position_state": "flat",
                    "position_side": "unknown",
                    "pending_entry_side": "buy",
                    "pending_entry_price": 183550.0,
                    "daily_pnl_points": 0,
                    "last_price": 183555.0,
                    "bid_price": 183550.0,
                    "ask_price": 183560.0,
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "pending_entry",
                    "side": "buy",
                    "price": 183550.0,
                    "score": 6,
                    "strategy_name": "DOM imbalance",
                    "reasons": ["macro_alta", "poc_suporte", "fluxo_scalper"],
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "executor_action",
                    "action": "entry_buy_limit",
                    "dry_run": False,
                    "x": 48,
                    "y": 413,
                    "modifier": "ctrl",
                    "price": 183550.0,
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "executor_result",
                    "action": "entry_buy_limit",
                    "dry_run": False,
                    "confirmed_popups": 0,
                    "method": "mouse_modifier_native",
                    "absolute_x": 341,
                    "absolute_y": 481,
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "entry",
                    "side": "buy",
                    "entry_price": 183550.0,
                    "score": 6,
                    "strategy_name": "DOM imbalance",
                    "reasons": ["macro_alta", "poc_suporte", "fluxo_scalper"],
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "orders_armed",
                    "side": "buy",
                    "stop_price": 183530.0,
                    "target_price": 183630.0,
                },
                ensure_ascii=True,
            ),
            json.dumps(
                {
                    "kind": "exit",
                    "side": "buy",
                    "reason": "target",
                    "pnl_points": 80,
                },
                ensure_ascii=True,
            ),
        ]
        for line in demo_lines:
            self._render_process_line(line)

    def run_prepare(self) -> None:
        profile = discover_latest_profile()
        if profile is None:
            messagebox.showerror("Perfil nao encontrado", "Nao encontrei o perfil do Profit em AppData.")
            self._set_banner("Nao encontrei o perfil do Profit. O robo nao pode continuar assim.", "error")
            return
        result = {
            "ui": prepare_profit_settings(profile),
            "native": prepare_native_profit_feed(profile),
        }
        patched = list(result["ui"].get("patched", [])) + list(result["native"].get("patched", []))
        self._append_log(f"Prepare aplicado. Arquivos ajustados: {len(patched)}", tag="ok")
        self.status_text.set("Prepare executado. Se o Profit estiver aberto, reinicie para consolidar UI e feed nativo.")
        self._set_banner("Profit preparado para UI e feed nativo. Reinicie o Profit antes de operar.", "warn")

    def run_diagnosis(self) -> None:
        self.status_text.set("Diagnosticando Profit, SuperDOM e fontes de dados...")
        self._set_banner("Diagnosticando ambiente. Aguarde o hub testar Profit, SuperDOM e fonte de dados.", "info")
        thread = threading.Thread(target=self._diagnosis_worker, daemon=True)
        thread.start()

    def _collect_diagnosis(self) -> dict[str, object]:
        payload = self._payload_from_form()
        asset = str(payload["asset"])
        execution_backend = str(payload.get("execution_backend", "dll"))
        native_export = read_profit_export_state(asset=asset)
        dll_status = asdict(inspect_profit_dll())
        ui = ProfitUiClient()
        ui.connect()
        try:
            ui.ensure_superdom()
        except Exception:
            pass
        calibration_exists = CALIBRATION_FILE.exists()
        calibration_ready = False
        if execution_backend == "dll":
            calibration_ready = True
        elif calibration_exists:
            try:
                calibration = SuperDomCalibration.load(str(CALIBRATION_FILE))
                calibration_ready = bool(
                    calibration.qty_field is not None
                    and calibration.price_field is not None
                    and calibration.buy_market is not None
                    and calibration.sell_market is not None
                    and calibration.zero_position is not None
                )
            except Exception:
                calibration_ready = False
        return {
            "profit_ui": ui.describe(),
            "native_export": native_export,
            "dll": dll_status,
            "rtd": asdict(probe_excel_rtd(asset)),
            "dde": asdict(probe_dde(asset)),
            "calibration_exists": calibration_exists,
            "calibration_ready": calibration_ready,
            "execution_backend": execution_backend,
        }

    def _diagnosis_worker(self) -> None:
        try:
            self.last_diagnosis = self._collect_diagnosis()
            self.root.after(0, lambda: self._apply_diagnosis(self.last_diagnosis))
        except Exception as exc:
            self.root.after(0, lambda: self._append_log(f"Falha no diagnostico: {type(exc).__name__}: {exc}"))
            self.root.after(0, lambda: self.status_text.set("Falha no diagnostico. Veja os logs."))

    def _apply_diagnosis(self, result: dict[str, object]) -> None:
        ui_info = result["profit_ui"]
        native_export = result["native_export"]
        dll = result["dll"]
        rtd = result["rtd"]
        dde = result["dde"]
        rtd_ok = bool(rtd["ok"])
        dde_ok = bool(dde["ok"])
        rtd_warning = str(rtd.get("details", {}).get("warning", "")).strip()
        dde_warning = str(dde.get("details", {}).get("warning", "")).strip()
        calibration_exists = bool(result["calibration_exists"])
        calibration_ready = bool(result.get("calibration_ready", False))
        feed_ready = bool(native_export.get("native_ready")) or rtd_ok
        dll_ready = bool(dll.get("execution_ready"))
        using_dll = str(result.get("execution_backend", "dll")) == "dll"
        feed_label = "dll" if using_dll and dll_ready else ("ok" if feed_ready else "pendente")
        lines = [
            f"Profit: {'ok' if ui_info['main_window'] else 'nao detectado'}",
            f"SuperDOM: {'aberto' if ui_info['superdom_open'] else 'nao aberto'}",
            f"DLL: {'ok' if dll_ready else ('ausente' if not dll.get('loaded') else 'bloqueada')}",
            f"Callbacks DLL: {'ok' if dll.get('callbacks_ready') else 'pendente'}",
            f"Feed Nativo: {feed_label}",
            f"Codigo: {native_export.get('asset_code', 'n/d')}",
            f"RTD: {'ok' if rtd_ok else 'pendente'}",
            f"DDE: {'ok' if dde_ok else 'opcional'}",
            f"Calibracao: {'opcional' if using_dll else ('ok' if calibration_ready else ('parcial' if calibration_exists else 'ausente'))}",
        ]
        self.env_summary.set(" | ".join(lines))
        self.status_text.set("Diagnostico concluido.")
        self._append_log(
            "Diagnostico: "
            + " | ".join(lines),
            tag="ok" if (dll_ready if using_dll else (feed_ready and calibration_exists)) else "warn",
        )
        if rtd_warning:
            self._append_log(f"RTD: {rtd_warning}", tag="warn")
        elif rtd_ok:
            self._append_log(
                f"RTD pronto para {rtd.get('details', {}).get('asset_code', 'n/d')} | "
                f"last={rtd.get('details', {}).get('last_price', 'n/d')} "
                f"bid={rtd.get('details', {}).get('bid_price', 'n/d')} "
                f"ask={rtd.get('details', {}).get('ask_price', 'n/d')}",
                tag="ok",
            )
        else:
            rtd_error = str(rtd.get("details", {}).get("error", "")).strip()
            if rtd_error:
                self._append_log(f"RTD ainda nao respondeu: {rtd_error}", tag="warn")
        if dde_warning:
            self._append_log(f"DDE opcional: {dde_warning}", tag="info")
        if using_dll and dll.get("blocking_reason"):
            self._append_log(f"ProfitDLL bloqueada: {dll.get('blocking_reason')}", tag="warn")
        elif dll_ready:
            self._append_log(
                "ProfitDLL pronta: "
                f"{dll.get('dll_path', 'n/d')} | "
                f"signatures={dll.get('signature_spec_loaded', False)} | "
                f"callbacks={dll.get('callbacks_ready', False)}",
                tag="ok",
            )
        if using_dll and dll_ready:
            self._set_banner("Diagnostico ok. ProfitDLL pronta para execucao oficial sem mouse.", "ok")
        elif using_dll and not dll_ready:
            self._set_banner(
                "Diagnostico parcial. A ProfitDLL ainda nao esta pronta para market data e roteamento oficiais sem mouse.",
                "error",
            )
        elif feed_ready and calibration_ready:
            self._set_banner("Diagnostico ok. O RTD esta utilizavel e a calibracao principal esta pronta.", "ok")
        elif feed_ready and calibration_exists:
            self._set_banner("Feed ok, mas a calibracao ainda esta parcial. Rode 'Calibrar DOM' para atualizar os controles.", "warn")
        elif feed_ready:
            self._set_banner("Feed ok, mas falta calibrar o DOM antes de operar.", "warn")
        else:
            hint = str(native_export.get("hint", "")).strip()
            if hint:
                self._set_banner(f"Diagnostico falhou. {hint}", "error")
            else:
                self._set_banner("Diagnostico falhou. O hub ainda nao encontrou RTD utilizavel.", "error")

    def run_calibration(self) -> None:
        self.status_text.set("Iniciando calibracao automatica do SuperDOM...")
        try:
            ui = ProfitUiClient()
            ui.connect()
            ui.ensure_superdom()
            calibration = ui.auto_calibrate_controls_only(self.asset_var.get().strip().upper())
            calibration.save(str(CALIBRATION_FILE))
            parts = [
                f"qty=({calibration.qty_field.x},{calibration.qty_field.y})" if calibration.qty_field else "qty=n/d",
                f"preco=({calibration.price_field.x},{calibration.price_field.y})" if calibration.price_field else "preco=n/d",
                f"compra_mkt=({calibration.buy_market.x},{calibration.buy_market.y})" if calibration.buy_market else "compra_mkt=n/d",
                f"venda_mkt=({calibration.sell_market.x},{calibration.sell_market.y})" if calibration.sell_market else "venda_mkt=n/d",
                f"zerar=({calibration.zero_position.x},{calibration.zero_position.y})" if calibration.zero_position else "zerar=n/d",
            ]
            self._append_log("Calibracao automatica salva em " f"{CALIBRATION_FILE} | " + " | ".join(parts), tag="ok")
            self.status_text.set("Calibracao automatica concluida.")
            if self._selected_robot().key in {"bot_opus", "opus_market", "simons_flow", "microstructure_balanced", "proflix"}:
                self._set_banner(
                    f"Calibracao automatica concluida e salva. O {self._selected_robot().name} ja pode usar estes controles.",
                    "ok",
                )
            else:
                self._set_banner("Calibracao automatica concluida. O DOM BOT ja pode usar estes controles.", "ok")
            self.last_diagnosis = self._collect_diagnosis()
            self._apply_diagnosis(self.last_diagnosis)
        except Exception as exc:
            messagebox.showerror("Calibracao", f"Nao consegui iniciar a calibracao:\n{exc}")
            self.status_text.set("Falha ao iniciar calibracao.")

    def _build_runtime_config(self, robot: RobotProfile) -> Path:
        payload = self._payload_from_form()
        editable_keys = {
            "asset",
            "contracts",
            "poll_interval_ms",
            "target_points",
            "stop_points",
            "breakeven_trigger",
            "breakeven_offset",
            "trailing_trigger",
            "trailing_distance",
            "time_stop_ms",
            "min_progress_points",
            "max_daily_loss",
            "max_consecutive_losses",
            "min_signal_score",
            "telemetry_interval_ms",
            "calibration_file",
            "source_priority",
            "indicator_ids",
        }
        for key, value in robot.config_overrides.items():
            if key not in editable_keys:
                payload[key] = value
        if robot.mode != "paper":
            payload["execution_backend"] = "dll"
        if payload.get("execution_backend") == "dll" or robot.key in {"microstructure_balanced", "proflix"}:
            payload["contracts"] = 1
        runtime_dir = APP_DIR / "runtime_configs"
        runtime_dir.mkdir(exist_ok=True)
        runtime_path = runtime_dir / f"{robot.key}_runtime.json"
        runtime_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        return runtime_path

    def play_selected_robot(self) -> None:
        robot = self._selected_robot()
        if self.running_process is not None:
            messagebox.showwarning("Processo em execucao", "Ja existe um robo rodando. Pare o processo antes de iniciar outro.")
            self._set_banner("Ja existe um robo rodando. Pare o processo atual antes de iniciar outro.", "warn")
            return
        if not self.save_form_to_config():
            return
        self.status_text.set(f"Executando fluxo completo para {robot.name}...")
        self._set_banner(f"Iniciando {robot.name}. Aguarde as mensagens de boot e de fonte conectada.", "info")
        thread = threading.Thread(target=self._play_worker, args=(robot,), daemon=True)
        thread.start()

    def _play_worker(self, robot: RobotProfile) -> None:
        try:
            profile = discover_latest_profile()
            if profile is not None:
                result = prepare_profit_settings(profile)
                patched = list(result.get("patched", []))
                self.root.after(0, lambda: self._append_log(f"UI do Profit revisada antes do play. Arquivos ajustados: {len(patched)}", tag="info"))
            self.last_diagnosis = self._collect_diagnosis()
            self.root.after(0, lambda: self._apply_diagnosis(self.last_diagnosis))
            self.root.after(0, lambda: self._continue_play(robot))
        except Exception as exc:
            self.root.after(0, lambda: self._append_log(f"Falha no Play Completo: {type(exc).__name__}: {exc}"))
            self.root.after(0, lambda: self.status_text.set("Falha no Play Completo. Veja os logs."))
            self.root.after(0, lambda: self._set_banner("Falha no Play Completo. Veja o log vermelho abaixo.", "error"))

    def _continue_play(self, robot: RobotProfile) -> None:
        payload = self._payload_from_form()
        using_dll = str(payload.get("execution_backend", "dll")) == "dll"
        if robot.mode != "paper":
            if not using_dll and not CALIBRATION_FILE.exists():
                messagebox.showwarning(
                    "Calibracao ausente",
                    "A calibracao do SuperDOM ainda nao existe. Rode 'Calibrar SuperDOM' antes do Play.",
                )
                self._set_banner("Falta calibrar o SuperDOM. Clique em '3. Calibrar DOM' antes de iniciar.", "warn")
                return
            if not using_dll and self.last_diagnosis is not None and not bool(self.last_diagnosis.get("calibration_ready", False)):
                messagebox.showwarning(
                    "Calibracao incompleta",
                    "A calibracao atual ainda nao tem os controles principais do SuperDOM. Rode 'Calibrar DOM' antes do Play.",
                )
                self._set_banner("A calibracao ainda esta incompleta para os controles do SuperDOM. Rode 'Calibrar DOM'.", "warn")
                return
            if self.last_diagnosis is not None:
                if using_dll:
                    dll = self.last_diagnosis.get("dll", {})
                    if not self.dry_run_var.get() and not bool(dll.get("execution_ready", False)):
                        messagebox.showwarning(
                            "ProfitDLL bloqueada",
                            str(dll.get("blocking_reason", "A ProfitDLL ainda nao esta pronta para roteamento oficial.")),
                        )
                        self._set_banner(
                            "A ProfitDLL ainda nao esta pronta. Corrija a DLL/assinaturas antes de iniciar sem mouse.",
                            "error",
                        )
                        return
                rtd_ok = bool(self.last_diagnosis["rtd"]["ok"])
                native_export = self.last_diagnosis.get("native_export", {})
                if not (rtd_ok or bool(native_export.get("native_ready"))):
                    messagebox.showwarning(
                        "Sem feed nativo",
                        "O RTD ainda nao respondeu para o ativo. Como o OCR foi removido do modo live, o robo so inicia quando o feed nativo do Profit estiver pronto.",
                    )
                    hint = str(native_export.get("hint", "")).strip()
                    if hint:
                        self._set_banner(f"Ainda sem feed nativo. {hint}", "error")
                    else:
                        self._set_banner("Ainda sem feed nativo. Rode o diagnostico e espere RTD ou DDE ficar ok.", "error")
                    return

        runtime_path = self._build_runtime_config(robot)
        self.runtime_config_path = runtime_path
        try:
            runtime_payload = json.loads(runtime_path.read_text(encoding="utf-8"))
            self._append_log(
                "Runtime carregado: "
                f"dry_run={runtime_payload.get('dry_run')} | "
                f"profile={runtime_payload.get('engine_profile')} | "
                f"target={runtime_payload.get('target_points')} | "
                f"stop={runtime_payload.get('stop_points')} | "
                f"time_stop_ms={runtime_payload.get('time_stop_ms')} | "
                f"min_progress={runtime_payload.get('min_progress_points')}",
                tag="boot",
            )
            self._append_log(f"Arquivo runtime: {runtime_path}")
        except Exception as exc:
            self._append_log(f"Falha ao ler runtime salvo: {type(exc).__name__}: {exc}", tag="error")
        if robot.mode == "paper":
            command = [sys.executable, "-u", str(BOT_SCRIPT), "paper", "--jsonl", str(SAMPLE_FEED)]
        else:
            command = [sys.executable, "-u", str(BOT_SCRIPT), "live", "--config", str(runtime_path)]
        self._start_subprocess(command, robot.name)

    def _start_subprocess(self, command: list[str], title: str) -> None:
        self._append_log(f"Iniciando {title}: {' '.join(command)}")
        self.status_text.set(f"Rodando {title}...")
        self.stop_requested = False
        for item in self.entries_table.get_children():
            self.entries_table.delete(item)
        self.runtime_state.set(f"Rodando: {title}")
        self.runtime_signal.set("Sinal: aguardando primeiro snapshot")
        self.runtime_position.set("Posicao: flat")
        self.runtime_price.set("Preco: aguardando")
        self.runtime_source.set("Fonte: conectando")
        self._set_banner(f"{title} iniciado. Aguarde aparecer 'Fonte conectada' e depois 'Monitorando fluxo'.", "info")
        self.monitor_tabs.select(1)
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.running_process = subprocess.Popen(
            command,
            cwd=str(APP_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=creationflags,
        )
        self.reader_thread = threading.Thread(target=self._read_process_output, args=(self.running_process,), daemon=True)
        self.reader_thread.start()

    def _read_process_output(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        for line in process.stdout:
            self.output_queue.put(line.rstrip())
        code = process.wait()
        self.output_queue.put(f"[process exited] code={code}")

    def stop_running_robot(self) -> None:
        if self.running_process is None:
            self.status_text.set("Nao existe processo rodando.")
            return
        try:
            self.stop_requested = True
            self._best_effort_cleanup_before_stop()
            self.running_process.terminate()
            self._append_log("Solicitado stop do robo em execucao.")
        except Exception as exc:
            self._append_log(f"Falha ao parar processo: {type(exc).__name__}: {exc}")
        finally:
            self.running_process = None
            self.status_text.set("Stop solicitado.")
            self.runtime_state.set("Parando processo...")
            self._set_banner("Stop solicitado. Aguarde o processo encerrar.", "warn")

    def _best_effort_cleanup_before_stop(self) -> None:
        try:
            ui = ProfitUiClient()
            ui.connect()
            ui.ensure_superdom()
            if CALIBRATION_FILE.exists():
                calibration = SuperDomCalibration.load(str(CALIBRATION_FILE))
            else:
                calibration = ui.auto_calibrate_controls_only(self.asset_var.get().strip() or "WINJ26")
                calibration.save(str(CALIBRATION_FILE))
            point = ui.cancel_all_and_zero_point(calibration)
            ui.click_relative(point)
            time.sleep(0.15)
            ui.click_relative(point)
            self._append_log("Limpeza de stop executada: Cancelar ordens + Zerar.", tag="warn")
        except Exception as exc:
            self._append_log(
                f"Falha na limpeza automatica antes do stop: {type(exc).__name__}: {exc}",
                tag="error",
            )

    def _flush_output_queue(self) -> None:
        while True:
            try:
                line = self.output_queue.get_nowait()
            except queue.Empty:
                break
            self._render_process_line(line)
            if line.startswith("[process exited]"):
                self.running_process = None
                code = self._extract_exit_code(line)
                if self.stop_requested:
                    self.status_text.set("Processo finalizado por parada manual.")
                    self.runtime_state.set("Parado manualmente")
                    self._set_banner("Processo parado por voce. Isso nao e erro.", "warn")
                    self.stop_requested = False
                elif code == 0:
                    self.status_text.set("Processo finalizado.")
                    self.runtime_state.set("Processo finalizado")
                    self._set_banner("Processo finalizado sem erro.", "ok")
                else:
                    self.status_text.set("Processo finalizado com erro.")
                    self.runtime_state.set("Processo finalizado com erro")
                    self._set_banner("O processo terminou com erro. Veja as ultimas linhas vermelhas do log.", "error")
        self.root.after(120, self._flush_output_queue)

    def _render_process_line(self, line: str) -> None:
        payload = self._safe_json_line(line)
        if payload is None:
            tag = "error" if "Falha" in line or "Traceback" in line else "info"
            if tag == "error":
                self.monitor_tabs.select(1)
            self._append_log(line, tag=tag)
            return

        kind = str(payload.get("kind", "info"))
        if kind == "boot":
            self.monitor_tabs.select(1)
            self.runtime_state.set("Inicializando robo...")
            self._set_banner("Robo iniciou. Agora ele vai tentar conectar a fonte de dados.", "info")
            self._append_log(payload.get("message", "Boot"), tag="boot")
            return
        if kind == "dll_preflight":
            execution_ready = bool(payload.get("execution_ready", False))
            dll_path = payload.get("dll_path", "n/d")
            blocking_reason = payload.get("blocking_reason")
            if execution_ready:
                self.runtime_state.set("ProfitDLL pronta")
                self._set_banner("ProfitDLL carregada e pronta para roteamento oficial.", "ok")
                self._append_log(f"DLL preflight ok | path={dll_path}", tag="ok")
            else:
                self.runtime_state.set("ProfitDLL bloqueada")
                self._set_banner("ProfitDLL ainda nao esta pronta para execucao oficial sem mouse.", "warn")
                self._append_log(
                    f"DLL preflight bloqueado | path={dll_path} | motivo={blocking_reason}",
                    tag="warn",
                )
            return
        if kind == "dll_connected":
            self.runtime_state.set("ProfitDLL conectada")
            self._set_banner("ProfitDLL conectada. O roteamento agora esta no backend nativo.", "ok")
            self._append_log(f"DLL conectada | path={payload.get('dll_path', 'n/d')}", tag="ok")
            return
        if kind == "dll_blocked":
            self.runtime_state.set("ProfitDLL bloqueada")
            self._set_banner("A execucao foi bloqueada porque a ProfitDLL nao esta pronta.", "error")
            self._append_log(f"DLL bloqueada | motivo={payload.get('message', 'n/d')}", tag="error")
            self.monitor_tabs.select(1)
            return
        if kind == "data_source":
            probe = payload.get("probe", {})
            source = probe.get("source", "n/d")
            details = probe.get("details", {})
            self.runtime_source.set(f"Fonte: {source}")
            self.runtime_state.set("Fonte conectada")
            self.runtime_signal.set("Sinal: aguardando primeira avaliacao")
            self._set_banner(f"Fonte conectada: {source}. O robo agora deve comecar a monitorar o fluxo.", "ok")
            self.runtime_price.set(
                f"Preco: {details.get('last_price', 'n/d')} | Bid {details.get('bid_price', 'n/d')} | Ask {details.get('ask_price', 'n/d')}"
            )
            self._append_log(f"Fonte ativa: {source} | {json.dumps(details, ensure_ascii=True)}", tag="ok")
            return
        if kind == "market_subscribed":
            self._append_log(
                f"MARKET SUBSCRIBED backend={payload.get('backend', 'n/d')} | fonte={payload.get('source', 'n/d')} | ativo={payload.get('asset', 'n/d')}",
                tag="ok",
            )
            return
        if kind == "order_sent":
            self.runtime_state.set("Ordem enviada")
            self._set_banner("Ordem enviada ao backend nativo. Agora o hub aguarda o aceite/executacao.", "info")
            self._append_log(
                f"ORDER SENT acao={payload.get('action', 'n/d')} lado={payload.get('side', 'n/d')} preco={payload.get('price', 'n/d')} contratos={payload.get('contracts', 'n/d')}",
                tag="warn",
            )
            return
        if kind == "order_ack":
            self.runtime_state.set("Ordem aceita pela DLL")
            self._set_banner("A DLL confirmou o envio da ordem.", "ok")
            self._append_log(
                f"ORDER ACK acao={payload.get('action', 'n/d')} export={payload.get('export_name', 'n/d')} resultado={payload.get('result', 'n/d')}",
                tag="ok",
            )
            return
        if kind == "order_filled":
            self.runtime_state.set("Ordem executada")
            self._set_banner("A DLL confirmou execucao da ordem.", "ok")
            self._append_log(
                f"ORDER FILLED lado={payload.get('side', 'n/d')} preco={payload.get('price', 'n/d')} contratos={payload.get('contracts', 'n/d')}",
                tag="entry",
            )
            return
        if kind == "position_open":
            self.runtime_state.set("Posicao aberta")
            self.runtime_position.set(
                f"Posicao: open {payload.get('side', '')} | entrada {payload.get('entry_price', 'n/d')} | contratos {payload.get('contracts', 'n/d')}"
            )
            self._set_banner("Posicao aberta no backend nativo.", "ok")
            self._append_log(
                f"POSITION OPEN lado={payload.get('side', 'n/d')} entrada={payload.get('entry_price', 'n/d')} contratos={payload.get('contracts', 'n/d')}",
                tag="ok",
            )
            return
        if kind == "position_flat":
            self.runtime_state.set("Posicao zerada")
            self.runtime_position.set("Posicao: flat")
            self._set_banner("Posicao zerada no backend nativo.", "info")
            self._append_log(
                f"POSITION FLAT motivo={payload.get('reason', 'n/d')}",
                tag="info",
            )
            return
        if kind == "status":
            leading = payload.get("leading_side", "flat")
            leading_score = payload.get("leading_score", 0)
            source = payload.get("source", "n/d")
            holdoff_reason = str(payload.get("holdoff_reason", "n/d"))
            pending_side = payload.get("pending_entry_side", "none")
            pending_price = payload.get("pending_entry_price", None)
            pending_score = payload.get("pending_entry_score", None)
            pending_market_side = payload.get("pending_market_side", "none")
            pending_market_price = payload.get("pending_market_price", None)
            position_state = payload.get("position_state", "flat")
            if position_state == "open":
                self.runtime_state.set("Operacao em acompanhamento")
                self._set_banner("Posicao aberta. O robo esta acompanhando stop, gain e risco do fluxo.", "ok")
                self.runtime_signal.set(
                    f"Sinal: posicao {payload.get('position_side', '')} | pnl={payload.get('current_pnl_points', 0)} | melhor={payload.get('best_gain_points', 0)}"
                )
            elif pending_market_side not in (None, "", "none"):
                self.runtime_state.set("Entrada a mercado enviada")
                self._set_banner("A entrada a mercado foi enviada. O robo aguarda a confirmacao da posicao.", "info")
                self.runtime_signal.set(
                    f"Sinal: confirmando entrada {pending_market_side} @ {pending_market_price if pending_market_price is not None else 'n/d'}"
                )
            elif pending_side not in (None, "", "none"):
                self.runtime_state.set("Ordem limite pendente")
                self._set_banner("Existe uma ordem limite pendente no DOM aguardando fill ou cancelamento.", "info")
                self.runtime_signal.set(
                    f"Sinal: aguardando fill {pending_side} @ {pending_price} | score={pending_score if pending_score is not None else 'n/d'}"
                )
            elif holdoff_reason == "pronto_para_entrada":
                self.runtime_state.set("Procurando ponto de entrada")
                self._set_banner("Setup armado. O robo esta procurando um ponto valido para apregoar a ordem limite.", "info")
                self.runtime_signal.set(
                    "Sinal: "
                    f"{leading} score={leading_score} | buy={payload.get('buy_score', 'n/d')} "
                    f"sell={payload.get('sell_score', 'n/d')} | pronto para entrada"
                )
            else:
                self.runtime_state.set("Aguardando setup")
                self._set_banner(
                    f"Aguardando setup: {self._fmt_holdoff_reason(holdoff_reason)}.",
                    "warn" if holdoff_reason not in ("sem_sinal", "score_abaixo_minimo") else "info",
                )
                self.runtime_signal.set(
                    "Sinal: "
                    f"{leading} score={leading_score} | buy={payload.get('buy_score', 'n/d')} "
                    f"sell={payload.get('sell_score', 'n/d')} | motivo={self._fmt_holdoff_reason(holdoff_reason)}"
                )
            self.runtime_source.set(f"Fonte: {source}")
            pending_text = (
                f" | pendente {pending_side} @ {pending_price}"
                if pending_side not in (None, "", "none")
                else ""
            )
            if pending_market_side not in (None, "", "none"):
                pending_text = f" | mercado {pending_market_side} @ {pending_market_price}"
            self.runtime_position.set(
                f"Posicao: {payload.get('position_state', 'flat')} {payload.get('position_side', '')}{pending_text} | pnl dia {payload.get('daily_pnl_points', 0)}"
            )
            self.runtime_price.set(
                f"Preco: {payload.get('last_price', 'n/d')} | Bid {payload.get('bid_price', 'n/d')} | Ask {payload.get('ask_price', 'n/d')}"
            )
            text = (
                f"STATUS {payload.get('engine_profile', 'n/d')} | lado={leading} score={leading_score} | "
                f"setup={payload.get('signal_strategy', 'n/d')} | "
                f"delta={payload.get('delta_1s', 'n/d')} | tape={payload.get('tape_qty', 'n/d')} | "
                f"imb={payload.get('top_imbalance', 'n/d')} | avg_imb={payload.get('avg_top_imbalance', 'n/d')} | "
                f"poc={payload.get('recent_poc', 'n/d')} | dist_poc={payload.get('distance_to_poc', 'n/d')} | "
                f"void+={payload.get('upper_void_ticks', 'n/d')} | void-={payload.get('lower_void_ticks', 'n/d')} | "
                f"motivo={holdoff_reason} | "
                f"buy={self._fmt_reasons(payload.get('buy_reasons'))} | "
                f"sell={self._fmt_reasons(payload.get('sell_reasons'))}"
            )
            self._append_log(text, tag="status")
            return
        if kind == "pending_entry":
            self.runtime_state.set("Ordem limite pendente")
            self._set_banner("Ordem limite apregoada no DOM. O robo agora aguarda o preenchimento ou o cancelamento do ponto.", "info")
            self.runtime_position.set(
                f"Posicao: flat | pendente {payload.get('side', '')} @ {payload.get('price', 'n/d')}"
            )
            self.runtime_signal.set(
                f"Sinal: aguardando fill {payload.get('side', '')} | estrategia {payload.get('strategy_name', 'n/d')} | score {payload.get('score', 'n/d')}"
            )
            self._append_log(
                f"PENDENTE {payload.get('side', '').upper()} estrategia={payload.get('strategy_name', 'n/d')} "
                f"preco={payload.get('price', 'n/d')} score={payload.get('score', 'n/d')} motivos={self._fmt_reasons(payload.get('reasons'))}",
                tag="warn",
            )
            return
        if kind == "entry_cancelled":
            self.runtime_state.set("Ordem limite cancelada")
            self._set_banner("O ponto perdeu relevancia e a ordem pendente foi cancelada.", "warn")
            self.runtime_position.set("Posicao: flat")
            self.runtime_signal.set(f"Sinal: cancelada | motivo {payload.get('reason', 'n/d')}")
            self._append_log(
                f"CANCELAMENTO {payload.get('side', '').upper()} preco={payload.get('price', 'n/d')} motivo={payload.get('reason', 'n/d')}",
                tag="warn",
            )
            return
        if kind == "entry":
            self.runtime_state.set("Operacao aberta")
            self._set_banner("Operacao aberta. O robo entrou no mercado.", "ok")
            self.runtime_position.set(
                f"Posicao: open {payload.get('side', '')} | entrada {payload.get('entry_price', payload.get('last_price', 'n/d'))} | score {payload.get('score', 'n/d')}"
            )
            self.runtime_signal.set(
                f"Sinal: entrada {payload.get('side', '')} | estrategia {payload.get('strategy_name', 'n/d')} | motivos {self._fmt_reasons(payload.get('reasons'))}"
            )
            self._append_entry_row(
                str(payload.get("ts", "")),
                str(payload.get("strategy_name", "n/d")),
                str(payload.get("side", "")),
                payload.get("entry_price", payload.get("last_price", "n/d")),
            )
            self._append_log(
                f"ENTRY {payload.get('side', '').upper()} estrategia={payload.get('strategy_name', 'n/d')} "
                f"preco={payload.get('entry_price', payload.get('last_price', 'n/d'))} score={payload.get('score', 'n/d')} motivos={self._fmt_reasons(payload.get('reasons'))}",
                tag="entry",
            )
            return
        if kind == "runtime_reload":
            self._append_log(
                "Runtime atualizado em execucao | estrategias="
                f"{json.dumps(payload.get('strategy_toggles', {}), ensure_ascii=True)}",
                tag="ok",
            )
            self._set_banner("Configuracao das estrategias atualizada no robo em execucao.", "ok")
            return
        if kind == "orders_armed":
            self.runtime_state.set("Stop e gain armados")
            self._set_banner("Posicao protegida com stop loss e stop gain no DOM.", "ok")
            self._append_log(
                f"PROTECAO side={payload.get('side', 'n/d')} stop={payload.get('stop_price', 'n/d')} target={payload.get('target_price', 'n/d')}",
                tag="ok",
            )
            return
        if kind == "runner_mode":
            self.runtime_state.set("Runner ativado")
            self._set_banner("Trade forte. O alvo foi removido e o robo vai seguir com trailing stop para tentar carregar mais.", "ok")
            self.runtime_signal.set(
                f"Sinal: runner {payload.get('side', '')} | melhor={payload.get('best_gain_points', 0)} | stop={payload.get('stop_price', 'n/d')}"
            )
            self._append_log(
                f"RUNNER side={payload.get('side', 'n/d')} melhor={payload.get('best_gain_points', 0)} stop={payload.get('stop_price', 'n/d')}",
                tag="ok",
            )
            return
        if kind == "orders_updated":
            self.runtime_state.set("Atualizando protecao")
            self._set_banner("O robo ajustou a protecao da operacao para defender o lucro.", "info")
            self._append_log(
                f"ATUALIZACAO {payload.get('order_kind', 'ordem')} valor={payload.get('stop_price', payload.get('target_price', 'n/d'))}",
                tag="info",
            )
            return
        if payload.get("dry_run") and payload.get("action"):
            self.runtime_state.set("Dry run em execucao")
            self._set_banner("Dry run ativo. O robo esta simulando a ordem sem enviar para o mercado.", "info")
            self._append_log(f"DRY RUN acao simulada: {payload.get('action')}", tag="warn")
            return
        if kind == "executor_action":
            action = payload.get("action", "n/d")
            mode = "dry_run" if payload.get("dry_run") else "live"
            self._append_log(
                f"EXECUTOR {mode} enviou {action} em x={payload.get('x', 'n/d')} y={payload.get('y', 'n/d')}",
                tag="warn" if payload.get("dry_run") else "ok",
            )
            return
        if kind == "executor_result":
            action = payload.get("action", "n/d")
            confirmed = payload.get("confirmed_popups", 0)
            method = payload.get("method", "n/d")
            self.runtime_state.set("Ordem enviada ao Profit")
            self._set_banner("Ordem enviada ao Profit. Agora acompanhe se houve entrada e depois a saida.", "ok")
            self._append_log(
                f"EXECUTOR confirmou envio de {action} | metodo={method} | "
                f"popups_fechados={confirmed} | abs=({payload.get('absolute_x', 'n/d')}, {payload.get('absolute_y', 'n/d')})",
                tag="ok",
            )
            return
        if kind == "feed_warning":
            self.runtime_state.set("Feed ocupado, tentando de novo")
            self._set_banner("A fonte nativa ficou ocupada neste ciclo. O robo continua rodando e vai tentar de novo.", "warn")
            self._append_log(
                f"FEED WARNING {payload.get('message', 'n/d')} | erro={payload.get('error', 'n/d')}",
                tag="warn",
            )
            return
        if kind == "exit":
            self.runtime_state.set("Operacao encerrada")
            self._set_banner("Operacao encerrada. Veja no log o motivo e o resultado.", "info")
            self.runtime_position.set("Posicao: flat")
            self.runtime_signal.set(f"Sinal: saida {payload.get('reason', '')} | pnl {payload.get('pnl_points', 0)}")
            self._append_log(
                f"EXIT {payload.get('side', '').upper()} pnl={payload.get('pnl_points', 0)} motivo={payload.get('reason', '')}",
                tag="exit",
            )
            return
        if kind == "summary":
            self.runtime_state.set("Resumo final")
            self._set_banner("Execucao encerrada. Confira o resumo final no log.", "info")
            self.runtime_signal.set(
                f"Sinal: trades={payload.get('closed_trades', 0)} | pnl dia={payload.get('daily_pnl_points', 0)} | bloqueado={payload.get('blocked', False)}"
            )
            self.monitor_tabs.select(1)
            self._append_log(f"SUMMARY {json.dumps(payload, ensure_ascii=True)}", tag="ok")
            return

        self._append_log(json.dumps(payload, ensure_ascii=True), tag="info")

    def _safe_json_line(self, line: str) -> Optional[dict[str, object]]:
        if not line.startswith("{"):
            return None
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _fmt_reasons(self, reasons) -> str:
        if not reasons:
            return "-"
        if isinstance(reasons, list):
            return ",".join(str(item) for item in reasons)
        return str(reasons)

    def _fmt_holdoff_reason(self, reason: str) -> str:
        mapping = {
            "bloqueado": "bloqueado por risco",
            "posicao_aberta": "ja esta posicionado",
            "aguardando_fill": "aguardando fill da ordem limite",
            "confirmando_entrada_mercado": "confirmando a entrada a mercado",
            "sem_diagnostico": "ainda sem diagnostico interno",
            "sem_sinal": "sem sinal suficiente",
            "score_abaixo_minimo": "score abaixo do minimo",
            "sem_confirmacao_final": "sem confirmacao final do setup",
            "cooldown_pos_saida": "cooldown depois da saida",
            "pronto_para_entrada": "pronto para entrada",
        }
        return mapping.get(reason, reason or "n/d")

    def _extract_exit_code(self, line: str) -> Optional[int]:
        marker = "code="
        if marker not in line:
            return None
        try:
            return int(line.split(marker, 1)[1].strip())
        except ValueError:
            return None

    def _append_entry_row(self, when_iso: str, strategy_name: str, side: str, price) -> None:
        try:
            hour = when_iso.split("T", 1)[1][:8]
        except Exception:
            hour = when_iso or "n/d"
        self.entries_table.insert(
            "",
            0,
            values=(
                hour,
                strategy_name or "n/d",
                side.upper() if side else "n/d",
                price if price is not None else "n/d",
            ),
        )
        children = self.entries_table.get_children()
        for item in children[120:]:
            self.entries_table.delete(item)

    def _append_log(self, message: str, *, tag: str = "info") -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{timestamp}] {message}\n", tag)
        self.log_text.see("end")
        with RUNTIME_LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")


def main() -> None:
    root = tk.Tk()
    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    app = RobotHubApp(root)
    _ = app
    root.mainloop()


if __name__ == "__main__":
    main()
