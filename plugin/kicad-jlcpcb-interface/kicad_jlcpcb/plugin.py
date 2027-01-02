"""Tk-based JLCPCB component browser launched as a KiCad schematic IPC action."""

from __future__ import annotations

import queue
import webbrowser
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from .catalogue_widgets import build_product_preview, display_product_image
from .media import download_product_image
from .model import (
    DEFAULT_PART_FIELD,
    SchematicComponent,
    find_linked_components,
    find_selected_component,
    search_components,
)
from .provider import JlcPartDetails, JlcSearchProvider
from .selection import focus_schematic_items
from .theme import UI_SPACING, AutoHideScrollbar, apply_tk_theme
from .tk_lifecycle import _acquire_tk_gc_lease, _release_tk_gc_lease
from .value_search import exact_passive_candidates, parse_passive_search_query

PLUGIN_IDENTIFIER = "org.uhrendoktor.kicadjlcpcb"


def _calculate_project_summary(components, provider) -> dict[str, int | float]:
    """Estimate schematic cost and catalogue coverage grouped by LCSC part number."""
    quantities = Counter(component.part_code for component in components)
    total_usd = 0.0
    priced_quantity = 0
    available_parts = 0
    short_parts = 0
    unknown_parts = 0
    for part_code, quantity in quantities.items():
        try:
            details = provider.lookup(part_code, force_refresh=True)
        except Exception:
            details = None
        if details is None:
            unknown_parts += 1
            continue
        unit_price = details.unit_price_usd
        tiers = details.buy_price_tiers or details.price_tiers
        if tiers:
            eligible = [tier for tier in tiers if tier.quantity <= quantity]
            # Below the first break, estimate at the first published price.
            # The summary is not a cart quote and excludes order constraints.
            tier = (
                max(eligible, key=lambda item: item.quantity)
                if eligible else min(tiers, key=lambda item: item.quantity)
            )
            unit_price = tier.unit_price_usd
        if unit_price is not None:
            total_usd += unit_price * quantity
            priced_quantity += quantity
        if details.stock is None:
            unknown_parts += 1
        elif details.stock >= quantity:
            available_parts += 1
        else:
            short_parts += 1
    return {
        "component_count": len(components),
        "unique_count": len(quantities),
        "total_usd": total_usd,
        "priced_quantity": priced_quantity,
        "available_parts": available_parts,
        "short_parts": short_parts,
        "unknown_parts": unknown_parts,
    }


def _download_product_image(url: str | tuple[str, ...]) -> bytes | None:
    """Backward-compatible wrapper around the shared multi-URL image loader."""
    return download_product_image(url)


class _TreeviewCellTooltip:
    """Show a delayed tooltip when hovering a specific Treeview cell column."""

    def __init__(self, widget: Any, column: str, text_provider: Any):
        import tkinter as tk

        self._tk = tk
        self.widget = widget
        self.column = column
        self.text_provider = text_provider
        self._after_id = None
        self._window = None
        self._pending_text = ""
        self._position = (8, 8)
        widget.bind("<Motion>", self._on_motion, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Destroy>", self._on_destroy, add="+")

    def _on_motion(self, event) -> None:
        try:
            row = self.widget.identify_row(event.y)
            region = self.widget.identify_region(event.x)
            column = self.widget.identify_column(event.x)
            text = (
                str(self.text_provider(row) or "").strip()
                if row and region == "cell" and column == self.column
                else ""
            )
        except self._tk.TclError:
            return

        self._position = (event.x_root + 12, event.y_root + 18)
        if text == self._pending_text:
            return
        self._hide()
        if not text:
            return
        self._pending_text = text
        try:
            self._after_id = self.widget.after(450, self._show)
        except self._tk.TclError:
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        try:
            if not self._pending_text or not self.widget.winfo_exists():
                return
            root = self.widget.winfo_toplevel()
            palette = getattr(root, "_kicad_jlcpcb_palette", {})
            window = self._tk.Toplevel(root)
            self._window = window
            window.withdraw()
            window.wm_overrideredirect(True)
            try:
                window.attributes("-topmost", True)
            except self._tk.TclError:
                pass
            label = self._tk.Label(
                window,
                text=self._pending_text,
                justify="left",
                anchor="w",
                wraplength=340,
                background=palette.get("surface_alt", "#e1e4e7"),
                foreground=palette.get("foreground", "#20252a"),
                padx=9,
                pady=6,
                borderwidth=1,
                relief="solid",
                highlightthickness=1,
                highlightbackground=palette.get("border", "#b8c0c8"),
            )
            label.pack()
            window.update_idletasks()
            x, y = self._position
            width = window.winfo_reqwidth()
            height = window.winfo_reqheight()
            x = max(8, min(x, window.winfo_screenwidth() - width - 8))
            if y + height > window.winfo_screenheight() - 8:
                y = max(8, y - height - 24)
            window.wm_geometry(f"+{x}+{y}")
            window.deiconify()
        except self._tk.TclError:
            self._window = None

    def _hide(self, _event=None) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except self._tk.TclError:
                pass
            self._after_id = None
        if self._window is not None:
            try:
                self._window.destroy()
            except self._tk.TclError:
                pass
            self._window = None
        self._pending_text = ""

    def _on_destroy(self, event) -> None:
        if event.widget is self.widget:
            self._hide()


class ComponentBrowser:
    """Search and inspect JLCPCB-linked symbols, then select them in Eeschema."""

    def __init__(
        self,
        schematic: Any,
        settings_directory: str | Path,
        selected_component: SchematicComponent | None = None,
        *,
        theme: str | None = None,
    ):
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.schematic = schematic
        self.selected_component = selected_component
        self.settings_directory = Path(settings_directory).expanduser()
        self.settings_directory.mkdir(parents=True, exist_ok=True)
        self.provider = JlcSearchProvider(
            self.settings_directory / "component-cache.sqlite3"
        )
        self.components: list[SchematicComponent] = []
        self.visible_components: dict[str, SchematicComponent] = {}
        self._catalogue_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="jlcpcb-catalogue"
        )
        self._summary_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="jlcpcb-overview"
        )
        self._catalogue_queue: queue.Queue[tuple[int, SchematicComponent, Future]] = (
            queue.Queue()
        )
        self._detail_token = 0
        self._summary_token = 0
        self._summary_future: Future | None = None
        self._summary_future_token = 0
        self._image_ref = None
        self._catalogue_details: JlcPartDetails | None = None
        self._alternatives: list[JlcPartDetails] = []
        self._alternative_by_iid: dict[str, JlcPartDetails] = {}
        self._alternative_tooltips: dict[str, str] = {}
        self._closed = False

        self.root = tk.Tk()
        self.palette = apply_tk_theme(self.root, theme)
        self.theme = self.root._kicad_jlcpcb_theme
        self.root.title(
            "JLCPCB Component Properties"
            if selected_component is not None
            else "JLCPCB Component Overview"
        )
        self.root.geometry("1260x1040" if selected_component is not None else "1480x1000")
        self.root.minsize(980 if selected_component is not None else 1040, 680)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.search_var = tk.StringVar()
        self.field_var = tk.StringVar(value=DEFAULT_PART_FIELD)
        self.status_var = tk.StringVar(value="Scanning the active schematic...")
        self.catalogue_status_var = tk.StringVar(value="")
        self.summary_status_var = tk.StringVar(
            value=""
        )
        self.summary_vars = {
            "components": tk.StringVar(value="—"),
            "parts": tk.StringVar(value="—"),
            "total": tk.StringVar(value="Loading…"),
            "availability": tk.StringVar(value="Loading…"),
        }
        self.detail_vars = {
            "reference": tk.StringVar(value="—"),
            "value": tk.StringVar(value="—"),
            "part": tk.StringVar(value="—"),
            "footprint": tk.StringVar(value="—"),
            "datasheet": tk.StringVar(value="—"),
            "sheet": tk.StringVar(value="—"),
            "schematic_mpn": tk.StringVar(value="—"),
            "manufacturer": tk.StringVar(value="—"),
            "mpn": tk.StringVar(value="—"),
            "package": tk.StringVar(value="—"),
            "description": tk.StringVar(value="—"),
            "stock": tk.StringVar(value="—"),
            "price": tk.StringVar(value="—"),
            "price_breaks": tk.StringVar(value="—"),
            "category": tk.StringVar(value="—"),
            "basic": tk.StringVar(value="—"),
            "attributes": tk.StringVar(value="—"),
            "source": tk.StringVar(value="—"),
        }
        # Widget callbacks and previously closed windows can leave Tcl cycles.
        # Neither catalogue worker may collect those cycles off the GUI thread.
        _acquire_tk_gc_lease()
        try:
            self._build_ui()
            self.refresh()
            self._poll_id = self.root.after(120, self._drain_catalogue_queue)
        except BaseException:
            self.close()
            raise

    def _build_ui(self) -> None:
        ttk = self.ttk
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        header = ttk.Frame(
            self.root,
            padding=(
                UI_SPACING["lg"],
                UI_SPACING["md"],
                UI_SPACING["lg"],
                UI_SPACING["sm"],
            ),
        )
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(
            header,
            text=(
                "JLCPCB Component Properties"
                if self.selected_component is not None
                else "JLCPCB Component Overview"
            ),
            style="Title.TLabel",
        ).grid(row=0, column=0, columnspan=5, sticky="w")

        if self.selected_component is None:
            ttk.Label(header, text="Search").grid(
                row=1,
                column=0,
                sticky="w",
                padx=(0, UI_SPACING["sm"]),
            )
            search = ttk.Entry(header, textvariable=self.search_var)
            search.grid(
                row=1,
                column=1,
                sticky="ew",
                padx=(0, UI_SPACING["md"]),
            )
            search.bind("<Return>", lambda _event: self._apply_filter())
            self.search_var.trace_add(
                "write", lambda *_args: self._apply_filter()
            )
            ttk.Label(header, text="Part-link field").grid(
                row=1,
                column=2,
                sticky="e",
                padx=(0, UI_SPACING["xs"]),
            )
            field_entry = ttk.Entry(
                header, textvariable=self.field_var, width=20
            )
            field_entry.grid(
                row=1,
                column=3,
                sticky="e",
                padx=(0, UI_SPACING["sm"]),
            )
            ttk.Button(
                header,
                text="Refresh",
                command=self.refresh,
                style="Primary.TButton",
            ).grid(row=1, column=4, sticky="e")

            overview = ttk.Frame(
                header,
                style="ProductPreview.TFrame",
                padding=(UI_SPACING["lg"], UI_SPACING["md"]),
            )
            self.project_overview_card = overview
            overview.grid(
                row=2,
                column=0,
                columnspan=5,
                sticky="ew",
                # Match the lower Panedwindow content edge as well as its
                # fixed scrollbar gutter.
                padx=(0, AutoHideScrollbar.ACTIVE_WIDTH + 4),
                pady=(UI_SPACING["md"], 0),
            )
            overview.columnconfigure((0, 1, 2, 3), weight=1)
            self.project_overview_title = ttk.Label(
                overview,
                text="DESIGN OVERVIEW",
                style="SectionTitleSurface.TLabel",
            )
            self.project_overview_title.grid(
                row=0,
                column=0,
                columnspan=4,
                sticky="w",
                pady=(0, UI_SPACING["sm"]),
            )
            for column, (label, key) in enumerate(
                (
                    ("LINKED COMPONENTS", "components"),
                    ("UNIQUE PARTS", "parts"),
                    ("ESTIMATED TOTAL · USD", "total"),
                    ("STOCK COVERAGE", "availability"),
                )
            ):
                cell = ttk.Frame(
                    overview,
                    style="ProductPreview.TFrame",
                )
                cell.grid(row=1, column=column, sticky="ew")
                key_label = ttk.Label(
                    cell,
                    text=label,
                    style="ProductKey.TLabel",
                )
                key_label.pack(anchor="w")
                if column == 0:
                    self.project_overview_first_key = key_label
                ttk.Label(
                    cell,
                    textvariable=self.summary_vars[key],
                    style="ProductMetric.TLabel",
                ).pack(
                    anchor="w",
                    pady=(UI_SPACING["xs"], 0),
                )
            ttk.Label(
                overview,
                textvariable=self.summary_status_var,
                style="ProductMeta.TLabel",
                wraplength=1150,
            ).grid(
                row=2,
                column=0,
                columnspan=4,
                sticky="w",
                pady=(UI_SPACING["xs"], 0),
            )
        else:
            ttk.Label(header, text="Part-link field").grid(
                row=1,
                column=0,
                sticky="w",
                padx=(0, UI_SPACING["sm"]),
            )
            field_entry = ttk.Entry(
                header, textvariable=self.field_var, width=24
            )
            field_entry.grid(
                row=1,
                column=1,
                sticky="w",
                padx=(0, UI_SPACING["md"]),
            )
            ttk.Button(
                header,
                text="Refresh",
                command=self.refresh,
                style="Primary.TButton",
            ).grid(row=1, column=2, sticky="w")

        # In overview mode the linked-parts table needs little vertical space,
        # while the combined photo/catalogue/MPN details need the full window
        # width. Stack those panes rather than squeezing the catalogue into a
        # narrow right-hand column. The focused properties window keeps its
        # wider, side-by-side detail presentation.
        body = ttk.Panedwindow(
            self.root,
            orient="vertical" if self.selected_component is None else "horizontal",
            style="TPanedwindow",
        )
        self.body = body
        body.grid(row=1, column=0, sticky="nsew", padx=UI_SPACING["lg"], pady=(0, UI_SPACING["md"]))
        if self.selected_component is None:
            list_frame = ttk.Frame(body)
            list_frame.columnconfigure(0, weight=1)
            list_frame.columnconfigure(1, minsize=AutoHideScrollbar.ACTIVE_WIDTH)
            list_frame.rowconfigure(0, weight=1)
            body.add(list_frame, weight=1)

            list_card = ttk.Frame(
                list_frame,
                style="Card.TFrame",
                padding=UI_SPACING["lg"],
            )
            self.component_list_card = list_card
            list_card.grid(row=0, column=0, sticky="nsew")
            list_card.columnconfigure(0, weight=1)
            list_card.rowconfigure(1, weight=1)
            self.component_list_title = ttk.Label(
                list_card,
                text="LINKED SCHEMATIC COMPONENTS",
                style="SectionTitleSurface.TLabel",
            )
            self.component_list_title.grid(
                row=0, column=0, sticky="w", pady=(0, UI_SPACING["sm"])
            )
            columns = ("reference", "value", "part", "footprint", "sheet")
            self.tree = ttk.Treeview(
                list_card, columns=columns, show="headings", selectmode="browse"
            )
            headings = {
                "reference": ("Reference", 90), "value": ("Value", 220),
                "part": ("LCSC / JLCPCB", 150), "footprint": ("Footprint", 190),
                "sheet": ("Sheet", 150),
            }
            for key, (label, width) in headings.items():
                self.tree.heading(key, text=label)
                self.tree.column(
                    key, width=width, minwidth=65,
                    stretch=key in {"value", "footprint", "sheet"}
                )
            self.tree.tag_configure("stripe-alt", background=self.palette["surface_alt"])
            self.tree.grid(row=1, column=0, sticky="nsew")
            self.tree_scrollbar = AutoHideScrollbar(
                list_frame,
                orient="vertical",
                command=self.tree.yview,
                palette=self.palette,
            )
            self.tree_scrollbar.grid(row=0, column=1, sticky="ns")
            self.tree.configure(yscrollcommand=self.tree_scrollbar.set)
            self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
            self.tree.bind("<Double-1>", lambda _event: self.select_selected())

        detail_padding = (
            (0, 0, 0, 0)
            if self.selected_component is None
            else (UI_SPACING["md"], 0, 0, 0)
        )
        detail_frame = ttk.Frame(body, padding=detail_padding)
        detail_frame.columnconfigure(0, weight=1)
        detail_frame.columnconfigure(1, minsize=AutoHideScrollbar.ACTIVE_WIDTH)
        detail_frame.rowconfigure(0, weight=1)
        body.add(
            detail_frame,
            weight=1 if self.selected_component is not None else 4,
        )

        detail_canvas = self.tk.Canvas(
            detail_frame,
            highlightthickness=0,
            borderwidth=0,
            background=self.palette["background"],
        )
        detail_canvas.grid(row=0, column=0, sticky="nsew")
        self.detail_scrollbar = AutoHideScrollbar(
            detail_frame,
            orient="vertical",
            command=detail_canvas.yview,
            palette=self.palette,
        )
        self.detail_scrollbar.grid(row=0, column=1, sticky="ns")
        detail_canvas.configure(yscrollcommand=self.detail_scrollbar.set)
        self.detail_canvas = detail_canvas

        content = ttk.Frame(detail_canvas)
        self.detail_content = content
        content_window = detail_canvas.create_window(
            (0, 0), window=content, anchor="nw"
        )
        content.columnconfigure(1, weight=1)

        def update_detail_scrollregion(_event=None) -> None:
            detail_canvas.configure(scrollregion=detail_canvas.bbox("all"))

        def fit_detail_content(event) -> None:
            detail_canvas.itemconfigure(content_window, width=event.width)

        def scroll_detail(event) -> None:
            if getattr(event, "num", None) == 4:
                detail_canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                detail_canvas.yview_scroll(1, "units")
            elif getattr(event, "delta", 0):
                detail_canvas.yview_scroll(int(-event.delta / 120), "units")

        content.bind("<Configure>", update_detail_scrollregion)
        detail_canvas.bind("<Configure>", fit_detail_content)
        detail_canvas.bind("<Enter>", lambda _event: detail_canvas.focus_set())
        detail_canvas.bind("<MouseWheel>", scroll_detail)
        detail_canvas.bind("<Button-4>", scroll_detail)
        detail_canvas.bind("<Button-5>", scroll_detail)

        content.columnconfigure(0, weight=1)
        self.product_preview = build_product_preview(
            content,
            self.tk,
            ttk,
            self.palette,
            self.detail_vars,
            self.catalogue_status_var,
            product_command=self.open_product_page,
            datasheet_command=self.open_datasheet,
            lcsc_command=self.search_lcsc,
            copy_lcsc_command=self.copy_part_id,
            variable_keys={"lcsc": "part", "library": "basic"},
        )
        self.product_preview.frame.grid(
            row=0, column=0, columnspan=2, sticky="ew"
        )
        self.image_label = self.product_preview.image_label
        self._image_ref = None

        catalogue_extra = ttk.Frame(
            content,
            style="Card.TFrame",
            padding=UI_SPACING["lg"],
        )
        self.catalogue_details_card = catalogue_extra
        catalogue_extra.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10)
        )
        catalogue_extra.columnconfigure(1, weight=1)
        ttk.Label(
            catalogue_extra,
            text="CATALOGUE DETAILS",
            style="SectionTitleSurface.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        for row, (label, key) in enumerate((
            ("Price breaks", "price_breaks"),
            ("Attributes", "attributes"),
        ), start=1):
            ttk.Label(
                catalogue_extra, text=label, style="CardMeta.TLabel"
            ).grid(
                row=row, column=0, sticky="nw", padx=(0, 14), pady=3
            )
            ttk.Label(
                catalogue_extra,
                textvariable=self.detail_vars[key],
                style="Card.TLabel",
                wraplength=860,
                justify="left",
            ).grid(row=row, column=1, sticky="ew", pady=3)

        alternatives = ttk.Frame(
            content,
            style="Card.TFrame",
            padding=UI_SPACING["lg"],
        )
        self.alternatives_card = alternatives
        alternatives.grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0)
        )
        alternatives.columnconfigure(0, weight=1)
        alternatives.rowconfigure(1, weight=1)
        self.alternatives_title = ttk.Label(
            alternatives,
            text="OTHER LISTINGS",
            style="SectionTitleSurface.TLabel",
        )
        self.alternatives_title.grid(
            row=0, column=0, columnspan=2, sticky="w",
            pady=(0, UI_SPACING["sm"]),
        )
        self.alternatives_status_var = self.tk.StringVar(value="")
        self.alternatives_tree = ttk.Treeview(
            alternatives,
            columns=("part", "mpn", "package", "match", "class", "stock", "minimum", "price"),
            show="headings",
            height=5,
            selectmode="browse",
        )
        alt_headings = {
            "part": ("JLCPCB part", 100),
            "mpn": ("Manufacturer P/N", 165),
            "package": ("Package", 75),
            "match": ("Match", 48),
            "class": ("Library", 75),
            "stock": ("Stock / status", 120),
            "minimum": ("Minimum", 85),
            "price": ("Lowest price break", 160),
        }
        for key, (label, width) in alt_headings.items():
            self.alternatives_tree.heading(key, text=label)
            self.alternatives_tree.column(
                key, width=width, minwidth=55, stretch=key in {"mpn", "price"}
            )
        self.alternatives_tree.tag_configure(
            "stripe-alt", background=self.palette["surface_alt"]
        )
        self.alternatives_tree.tag_configure(
            "basic", foreground=self.palette["basic_foreground"]
        )
        self.alternatives_tree.tag_configure(
            "extended", foreground=self.palette["muted"]
        )
        self.alternatives_tree.tag_configure(
            "unknown", foreground=self.palette["muted"]
        )
        self.alternatives_tree.grid(row=1, column=0, sticky="nsew")
        self.alternatives_scrollbar = AutoHideScrollbar(
            alternatives,
            orient="vertical",
            command=self.alternatives_tree.yview,
            palette=self.palette,
        )
        self.alternatives_scrollbar.grid(row=1, column=1, sticky="ns")
        self.alternatives_tree.configure(yscrollcommand=self.alternatives_scrollbar.set)
        self.alternatives_tooltip = _TreeviewCellTooltip(
            self.alternatives_tree,
            "#4",
            lambda iid: self._alternative_tooltips.get(iid, ""),
        )
        self.alternatives_tree.bind(
            "<Double-1>", lambda _event: self.open_selected_alternative()
        )
        ttk.Label(
            alternatives,
            textvariable=self.alternatives_status_var,
            style="Muted.TLabel",
            wraplength=850,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))

        schematic = ttk.Frame(
            content,
            style="Card.TFrame",
            padding=UI_SPACING["lg"],
        )
        self.schematic_properties_card = schematic
        schematic.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        schematic.columnconfigure(1, weight=1)
        ttk.Label(
            schematic,
            text="SCHEMATIC PROPERTIES",
            style="SectionTitleSurface.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        schematic_fields = (
            ("Reference", "reference"),
            ("Value", "value"),
            ("LCSC / JLCPCB", "part"),
            ("MPN property", "schematic_mpn"),
            ("Footprint", "footprint"),
            ("Datasheet", "datasheet"),
            ("Sheet", "sheet"),
        )
        for row, (label, key) in enumerate(schematic_fields, start=1):
            ttk.Label(schematic, text=label, style="CardMeta.TLabel").grid(
                row=row, column=0, sticky="nw", padx=(0, 14), pady=3
            )
            ttk.Label(
                schematic,
                textvariable=self.detail_vars[key],
                style="Card.TLabel",
                wraplength=430,
                justify="left",
            ).grid(row=row, column=1, sticky="ew", pady=3)

        actions = ttk.Frame(content, padding=(UI_SPACING["lg"], 0))
        actions.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Button(
            actions, text="Select in schematic", command=self.select_selected,
            style="Primary.TButton"
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            actions,
            text="Select same part on sheet",
            command=self.select_same_part_on_sheet,
        ).pack(side="left")

        footer = ttk.Frame(self.root, padding=(16, 0, 16, 12))
        footer.grid(row=2, column=0, sticky="ew")
        ttk.Separator(footer).pack(fill="x", pady=(0, 8))
        ttk.Label(footer, textvariable=self.status_var).pack(anchor="w")

    def refresh(self) -> None:
        """Re-read symbols from the schematic view and refresh the visible details."""
        property_name = self.field_var.get().strip() or DEFAULT_PART_FIELD
        try:
            self.components = find_linked_components(self.schematic, property_name)
            if self.selected_component is not None:
                refreshed = next(
                    (
                        item for item in self.components
                        if item.reference == self.selected_component.reference
                        and item.sheet_path == self.selected_component.sheet_path
                    ),
                    None,
                )
                if refreshed is not None:
                    self.selected_component = refreshed
                self._show_component(self.selected_component)
                self.status_var.set(
                    f"Showing JLCPCB properties for {self.selected_component.reference}."
                )
            else:
                self._apply_filter()
                self._refresh_project_summary()
                self.status_var.set(
                    f"Found {len(self.components)} symbol instance(s) with '{property_name}'."
                )
        except Exception as exc:
            self.messagebox.showerror("Schematic scan failed", str(exc), parent=self.root)
            self.status_var.set(f"Scan failed: {exc}")

    def _apply_filter(self) -> None:
        if not hasattr(self, "tree"):
            return
        filtered = search_components(self.components, self.search_var.get())
        self.tree.delete(*self.tree.get_children())
        self.visible_components.clear()
        for index, component in enumerate(filtered):
            item_id = f"component-{index}"
            self.visible_components[item_id] = component
            self.tree.insert(
                "",
                "end",
                iid=item_id,
                values=(
                    component.reference,
                    component.value,
                    component.part_code,
                    component.footprint,
                    component.sheet_path,
                ),
                tags=("stripe-alt",) if index % 2 else (),
            )
        if filtered:
            first = self.tree.get_children()[0]
            self.tree.selection_set(first)
            self.tree.focus(first)
            self._show_component(self.visible_components[first])
        else:
            self._detail_token += 1
            self._clear_detail()
        self.status_var.set(
            f"Showing {len(filtered)} of {len(self.components)} linked component(s)."
        )

    def _selected_component(self) -> SchematicComponent | None:
        if self.selected_component is not None:
            return self.selected_component
        selected = self.tree.selection()
        if not selected:
            return None
        return self.visible_components.get(selected[0])

    def _on_tree_select(self, _event=None) -> None:
        component = self._selected_component()
        if component is not None:
            self._show_component(component)

    def _show_component(self, component: SchematicComponent) -> None:
        if self.selected_component is not None:
            self.root.title(f"JLCPCB Component Properties — {component.reference}")
        self.detail_vars["reference"].set(component.reference or "—")
        self.detail_vars["value"].set(component.value or "—")
        self.detail_vars["part"].set(component.part_code or "—")
        self.detail_vars["footprint"].set(component.footprint or "—")
        self.detail_vars["datasheet"].set(self._format_datasheet_display(component.datasheet))
        self.detail_vars["sheet"].set(component.sheet_path or "—")
        self.detail_vars["schematic_mpn"].set(
            component.manufacturer_part_number or "—"
        )
        self._clear_catalogue_detail()
        self.catalogue_status_var.set("Loading catalogue metadata…")
        self.image_label.configure(
            image="",
            text="Loading catalogue information…",
            padding=30,
        )
        self._image_ref = None

        self._detail_token += 1
        token = self._detail_token
        try:
            provider = self.provider
            catalogue_queue = self._catalogue_queue
            future = self._catalogue_executor.submit(
                self._load_catalogue_details, provider, component
            )

            def enqueue_catalogue_result(
                completed: Future,
                *,
                result_queue=catalogue_queue,
                result_token=token,
                result_component=component,
            ) -> None:
                # The worker callback must not close over ComponentBrowser:
                # its Tk variables and root may otherwise be finalized on this
                # worker thread when the completed Future is released.
                result_queue.put(
                    (result_token, result_component, completed)
                )

            future.add_done_callback(enqueue_catalogue_result)
        except ValueError:
            self.catalogue_status_var.set(
                "This field does not contain a recognizable LCSC part number."
            )

    @staticmethod
    def _load_catalogue_details(
        provider: JlcSearchProvider,
        component: SchematicComponent,
    ) -> tuple[JlcPartDetails | None, bytes | None, list[JlcPartDetails], str]:
        """Fetch supplier details without retaining the Tk browser in the worker."""
        details = provider.lookup(component.part_code, force_refresh=True)
        image_data = (
            _download_product_image(details.image_urls or (details.image_url,))
            if details is not None and (details.image_urls or details.image_url)
            else None
        )
        mpn = component.manufacturer_part_number or (
            details.manufacturer_part_number if details is not None else ""
        )
        alternatives: list[JlcPartDetails] = []
        search_errors: list[str] = []
        if mpn and details is not None:
            try:
                alternatives = list(provider.search_by_mpn(mpn))[:5]
            except Exception as exc:
                search_errors.append(f"MPN search: {exc}")

        # A sparse MPN search should not hide interchangeable simple passives.
        # Use the schematic value and exact KiCad footprint to discover more
        # candidates, but keep the MPN-ranked results at the top.
        if details is not None and len(alternatives) < 5:
            reference = str(component.reference or "").strip().upper()
            expected_kind = (
                "resistor" if reference.startswith("R")
                else "capacitor" if reference.startswith("C")
                else ""
            )
            value = str(component.value or "").strip()
            footprint = str(component.footprint or "").strip()
            if expected_kind and value and footprint:
                try:
                    criteria = parse_passive_search_query(value)
                    if criteria.kind == expected_kind:
                        keyword_results = provider.search_by_keyword(
                            criteria.supplier_query
                        )
                        passive_matches = exact_passive_candidates(
                            criteria.supplier_query,
                            keyword_results,
                            footprint=footprint,
                            max_results=5,
                        )
                        known_codes = {item.lcsc for item in alternatives}
                        for candidate, _draft in passive_matches:
                            if candidate.lcsc in known_codes:
                                continue
                            alternatives.append(candidate)
                            known_codes.add(candidate.lcsc)
                            if len(alternatives) == 5:
                                break
                except Exception as exc:
                    search_errors.append(f"passive value/footprint search: {exc}")

        # Search listings can omit the quantity-price ladder even when their
        # individual catalogue detail record contains it. Resolve only those
        # sparse rows, and reuse the already-loaded selected part when possible.
        priced_alternatives: list[JlcPartDetails] = []
        for alternative in alternatives:
            if alternative.buy_price_tiers or alternative.price_tiers:
                priced_alternatives.append(alternative)
                continue
            try:
                price_details = (
                    details
                    if alternative.lcsc == details.lcsc
                    else provider.lookup(alternative.lcsc, force_refresh=True)
                )
            except Exception:
                price_details = None
            if price_details is not None:
                alternative = replace(
                    alternative,
                    unit_price_usd=(
                        alternative.unit_price_usd
                        if alternative.unit_price_usd is not None
                        else price_details.unit_price_usd
                    ),
                    price_tiers=price_details.price_tiers or alternative.price_tiers,
                    buy_price_tiers=(
                        price_details.buy_price_tiers or alternative.buy_price_tiers
                    ),
                )
            priced_alternatives.append(alternative)
        alternatives = priced_alternatives

        return details, image_data, alternatives, "; ".join(search_errors)

    def _drain_catalogue_queue(self) -> None:
        if self._closed:
            return
        while True:
            try:
                token, _component, future = self._catalogue_queue.get_nowait()
            except queue.Empty:
                break
            if token != self._detail_token:
                continue
            try:
                details, image_data, alternatives, alternative_error = future.result()
            except Exception as exc:
                self.catalogue_status_var.set(f"Catalogue lookup failed: {exc}")
                continue
            if details is None:
                self.catalogue_status_var.set(
                    "No catalogue match was found. The part can still be opened in LCSC."
                )
                continue
            self._show_catalogue_details(
                details, image_data, alternatives, alternative_error
            )
        summary_future = self._summary_future
        if summary_future is not None and summary_future.done():
            self._summary_future = None
            if self._summary_future_token == self._summary_token:
                try:
                    self._display_project_summary(summary_future.result())
                except Exception as exc:
                    self.summary_status_var.set(f"Catalogue summary unavailable: {exc}")
                    self.summary_vars["total"].set("Unavailable")
                    self.summary_vars["availability"].set("Unknown")
        self._poll_id = self.root.after(120, self._drain_catalogue_queue)

    def _refresh_project_summary(self) -> None:
        if self.selected_component is not None:
            return
        self._summary_token += 1
        self._summary_future_token = self._summary_token
        if self._summary_future is not None:
            self._summary_future.cancel()
        self.summary_status_var.set("Loading catalogue prices and stock…")
        self.summary_vars["components"].set(f"{len(self.components):,}")
        self.summary_vars["parts"].set("Loading…")
        self.summary_vars["total"].set("Loading…")
        self.summary_vars["availability"].set("Loading…")
        self._summary_future = self._summary_executor.submit(
            _calculate_project_summary, tuple(self.components), self.provider
        )

    def _display_project_summary(self, summary: dict[str, int | float]) -> None:
        count = int(summary["component_count"])
        priced = int(summary["priced_quantity"])
        self.summary_vars["components"].set(f"{count:,}")
        self.summary_vars["parts"].set(f"{int(summary['unique_count']):,}")
        total = f"USD {float(summary['total_usd']):,.4f}" if priced else "—"
        if priced and priced < count:
            total += " *"
        self.summary_vars["total"].set(total)
        self.summary_vars["availability"].set(
            f"{int(summary['available_parts'])} ready · "
            f"{int(summary['short_parts'])} short · "
            f"{int(summary['unknown_parts'])} unknown"
        )
        self.summary_status_var.set("")

    @staticmethod
    def _format_datasheet_display(url: str) -> str:
        """Keep the schematic properties card readable while retaining the full URL for opening."""
        parsed = urlparse(str(url or ""))
        if parsed.scheme == "https" and parsed.hostname:
            filename = Path(parsed.path).name
            return f"{parsed.hostname} / {filename}" if filename else parsed.hostname
        return str(url or "—")

    @staticmethod
    def _is_https_url(url: str) -> bool:
        parsed = urlparse(str(url or ""))
        return parsed.scheme == "https" and bool(parsed.hostname)

    def _clear_catalogue_detail(self) -> None:
        self._catalogue_details = None
        for key in (
            "manufacturer",
            "mpn",
            "package",
            "description",
            "stock",
            "price",
            "price_breaks",
            "category",
            "basic",
            "attributes",
            "source",
        ):
            self.detail_vars[key].set("—")
        self.catalogue_status_var.set("")
        self._alternatives.clear()
        self._alternative_by_iid.clear()
        self._alternative_tooltips.clear()
        if hasattr(self, "alternatives_tree"):
            self.alternatives_tree.delete(*self.alternatives_tree.get_children())
            self.alternatives_status_var.set("No MPN alternatives loaded.")

    def _show_catalogue_details(
        self,
        details: JlcPartDetails,
        image_data: bytes | None,
        alternatives: list[JlcPartDetails],
        alternative_error: str = "",
    ) -> None:
        self._catalogue_details = details
        self.detail_vars["manufacturer"].set(details.manufacturer or "—")
        self.detail_vars["mpn"].set(details.manufacturer_part_number or "—")
        self.detail_vars["package"].set(details.package or "—")
        self.detail_vars["description"].set(details.description or "—")
        self.detail_vars["stock"].set(
            f"{details.stock:,}" if details.stock is not None else "Unknown"
        )
        supplied_mpn = (
            self.selected_component.manufacturer_part_number
            if self.selected_component is not None
            else ""
        )
        self.detail_vars["mpn"].set(
            supplied_mpn or details.manufacturer_part_number or "—"
        )
        if details.unit_price_usd is None:
            price = "Unknown"
        elif details.unit_price_usd < 0.01:
            price = f"USD {details.unit_price_usd:.6f}"
        else:
            price = f"USD {details.unit_price_usd:.4f}"
        self.detail_vars["price"].set(price)
        price_tiers = details.buy_price_tiers or details.price_tiers
        self.detail_vars["price_breaks"].set(
            "\n".join(
                f"{tier.quantity:,}+ : USD {tier.unit_price_usd:.6f}"
                for tier in price_tiers[:6]
            )
            or (price if price != "Unknown" else "Unknown")
        )
        self.detail_vars["category"].set(details.category or "—")
        if details.is_basic is True:
            library_class = "Basic"
        elif details.is_basic is False:
            library_class = "Extended"
        else:
            library_class = "Unknown"
        if details.is_preferred is True:
            library_class += " · Preferred"
        self.detail_vars["basic"].set(library_class)

        attributes = list(details.attributes.items())[:8]
        attribute_text = "\n".join(
            f"{name}: {value}" for name, value in attributes
        )
        self.detail_vars["attributes"].set(attribute_text or "—")
        self.detail_vars["source"].set(details.source_label or "JLCPCB")
        self.catalogue_status_var.set("")
        self._show_product_image(image_data)
        self._show_alternatives(alternatives, details.lcsc, alternative_error)

    def _show_product_image(self, image_data: bytes | None) -> None:
        self._image_ref = display_product_image(
            self.image_label, image_data, self.root, size=(180, 140)
        )

    def _clear_detail(self) -> None:
        for variable in self.detail_vars.values():
            variable.set("—")
        self._catalogue_details = None
        self._image_ref = None
        self._alternatives.clear()
        self._alternative_by_iid.clear()
        self._alternative_tooltips.clear()
        if hasattr(self, "alternatives_tree"):
            self.alternatives_tree.delete(*self.alternatives_tree.get_children())
            self.alternatives_status_var.set("No linked component selected.")
        if hasattr(self, "product_button"):
            self.product_button.configure(state="disabled")
            self.datasheet_button.configure(state="disabled")
        self.image_label.configure(
            image="",
            text="No linked schematic components match the search",
            padding=30,
        )
        self.catalogue_status_var.set("")


    @staticmethod
    def _alternative_price(details: JlcPartDetails) -> str:
        tiers = details.buy_price_tiers or details.price_tiers
        if tiers:
            tier = min(tiers, key=lambda item: item.unit_price_usd)
            return f"USD {tier.unit_price_usd:.6f} @ {tier.quantity:,}+"
        if details.unit_price_usd is not None:
            return f"USD {details.unit_price_usd:.6f}"
        return "—"

    @staticmethod
    def _alternative_match_indicator(details: JlcPartDetails) -> tuple[str, str]:
        if details.mpn_match is True:
            return "✓", "Exact manufacturer part-number match."
        if details.mpn_match is False:
            return (
                "≈",
                "Related manufacturer part number returned by JLCPCB. "
                "Check the datasheet before treating it as a substitute.",
            )
        return (
            "◇",
            "Matches the schematic component value and footprint/package. "
            "The manufacturer part number is not an exact match.",
        )

    @staticmethod
    def _alternative_row_tags(details: JlcPartDetails, index: int) -> tuple[str, ...]:
        if details.is_basic is True:
            classification = "basic"
        elif details.is_basic is False:
            classification = "extended"
        else:
            classification = "unknown"
        return (classification, "stripe-alt") if index % 2 else (classification,)

    @staticmethod
    def _alternative_minimum(details: JlcPartDetails) -> str:
        minimum = details.min_purchase_num
        if minimum is None:
            minimum = details.pre_min_purchase_num
        return f"{minimum:,}" if minimum else "—"

    @staticmethod
    def _alternative_stock(details: JlcPartDetails) -> str:
        if details.stock is None:
            return "Unknown"
        if details.stock > 0:
            return f"{details.stock:,}"
        if details.is_buyable is True and (details.can_presale_number or 0) > 0:
            return "Pre-order"
        return "Out of stock"

    def _show_alternatives(
        self,
        alternatives: list[JlcPartDetails],
        selected_lcsc: str,
        search_error: str = "",
    ) -> None:
        self._alternatives = list(alternatives)
        self._alternative_by_iid.clear()
        self._alternative_tooltips.clear()
        self.alternatives_tree.delete(*self.alternatives_tree.get_children())
        if not alternatives:
            self.alternatives_status_var.set(
                f"Alternative search failed: {search_error}"
                if search_error
                else (
                    "No purchasable MPN or matching passive value/footprint "
                    "listings were returned by JLCPCB."
                )
            )
            return

        for index, details in enumerate(alternatives):
            iid = f"alternative-{index}"
            self._alternative_by_iid[iid] = details
            library = (
                "Basic" if details.is_basic is True
                else "Extended" if details.is_basic is False
                else "Unknown"
            )
            if details.is_preferred:
                library += " · Preferred"
            match_icon, match_tooltip = self._alternative_match_indicator(details)
            self._alternative_tooltips[iid] = match_tooltip
            self.alternatives_tree.insert(
                "",
                "end",
                iid=iid,
                tags=self._alternative_row_tags(details, index),
                values=(
                    details.lcsc + ("  ✓" if details.lcsc == selected_lcsc else ""),
                    details.manufacturer_part_number or "—",
                    details.package or "—",
                    match_icon,
                    library,
                    self._alternative_stock(details),
                    self._alternative_minimum(details),
                    self._alternative_price(details),
                ),
            )
        self.alternatives_status_var.set(
            f"{len(alternatives)} purchasable listings · double-click to open"
        )

    def open_selected_alternative(self) -> None:
        selected = self.alternatives_tree.selection()
        if not selected:
            return
        details = self._alternative_by_iid.get(selected[0])
        if details is not None:
            self._open_url(details.product_url)

    def _select_symbols(self, components: list[SchematicComponent]) -> None:
        if not components:
            return
        try:
            sheet_paths = {component.sheet_path for component in components}
            if len(sheet_paths) != 1:
                raise ValueError(
                    "KiCad FocusOnItems can navigate only one sheet per operation."
                )

            symbols = [component.symbol for component in components]
            target_schematic = self.schematic
            if getattr(symbols[0], "path", None) is not None:
                from google.protobuf.empty_pb2 import Empty
                from kipy.proto.common.commands import editor_commands_pb2

                target_schematic = focus_schematic_items(
                    self.schematic,
                    symbols,
                    editor_commands_pb2.FocusOnItems,
                    Empty,
                )

            target_schematic.clear_selection()
            target_schematic.add_to_selection(symbols)
            references = ", ".join(component.reference for component in components)
            self.status_var.set(
                f"Navigated to {components[0].sheet_path}; selected "
                f"{len(components)} symbol(s): {references}"
            )
        except Exception as exc:
            self.messagebox.showerror(
                "KiCad selection failed",
                "KiCad could not navigate to and select these schematic symbols. "
                "The active KiCad build must expose the FocusOnItems sheet-path API.\n\n"
                f"{exc}",
                parent=self.root,
            )
            self.status_var.set(f"Selection failed: {exc}")

    def select_selected(self) -> None:
        component = self._selected_component()
        if component is not None:
            self._select_symbols([component])

    def select_same_part_on_sheet(self) -> None:
        component = self._selected_component()
        if component is None:
            return
        matching = [
            candidate
            for candidate in self.components
            if candidate.part_code.casefold() == component.part_code.casefold()
            and candidate.sheet_path == component.sheet_path
        ]
        self._select_symbols(matching)

    def copy_part_id(self) -> None:
        component = self._selected_component()
        if component is None:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(component.part_code)
        self.status_var.set(f"Copied {component.part_code} to clipboard.")

    def _open_url(self, url: str) -> None:
        parsed = urlparse(str(url or ""))
        if parsed.scheme != "https" or not parsed.hostname:
            self.messagebox.showinfo(
                "No link available",
                "There is no valid HTTPS link for this component.",
                parent=self.root,
            )
            return
        webbrowser.open_new_tab(url)

    def search_lcsc(self) -> None:
        component = self._selected_component()
        if component is not None:
            self._open_url(
                f"https://www.lcsc.com/search?q={quote_plus(component.part_code)}"
            )

    def open_product_page(self) -> None:
        details = self._catalogue_details
        if details is not None:
            self._open_url(details.product_url)
        else:
            self.search_lcsc()

    def open_datasheet(self) -> None:
        details = self._catalogue_details
        if details is not None and details.datasheet_url:
            self._open_url(details.datasheet_url)
            return
        component = self._selected_component()
        if component is not None and component.datasheet:
            self._open_url(component.datasheet)
        else:
            self.messagebox.showinfo(
                "No datasheet",
                "This symbol and the catalogue do not provide a datasheet URL.",
                parent=self.root,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        # Keep the Tcl interpreter alive while pending catalogue work finishes.
        # Worker functions do not call Tk; joining them here prevents a future
        # callback/final reference from extending the window's lifetime beyond
        # the UI thread that owns its interpreter.
        state = self.__dict__
        root = state["root"]
        try:
            root.after_cancel(state.get("_poll_id"))
        except Exception:
            pass
        state["_catalogue_executor"].shutdown(wait=True, cancel_futures=True)
        state["_summary_executor"].shutdown(wait=True, cancel_futures=True)

        # Drop every Browser-owned reference on the UI thread, not only the
        # StringVars and PhotoImage. Tk widgets, command callbacks and the
        # interpreter must all be finalized on the thread that created them.
        state.clear()
        self._closed = True
        try:
            root.destroy()
        finally:
            _release_tk_gc_lease()

    def run(self) -> None:
        self.root.mainloop()


def _run_component_window(*, selected_component_only: bool) -> None:
    """Connect to the launching Eeschema instance and open the requested view."""
    try:
        from kipy import KiCad

        kicad = KiCad()
        schematic = kicad.get_schematic()
        if schematic is None:
            raise RuntimeError(
                "No active schematic was found. Open a project in Eeschema and try again."
            )
        selected_component = (
            find_selected_component(schematic) if selected_component_only else None
        )
        settings_directory = Path(
            kicad.get_plugin_settings_path(PLUGIN_IDENTIFIER)
        ).expanduser()
        settings_directory.mkdir(parents=True, exist_ok=True)
        ComponentBrowser(
            schematic, settings_directory, selected_component=selected_component
        ).run()
    except Exception as exc:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        if selected_component_only and isinstance(exc, ValueError):
            messagebox.showinfo("JLCPCB Component Properties", str(exc), parent=root)
        else:
            messagebox.showerror("KiCad JLCPCB Interface", str(exc), parent=root)
        root.destroy()


def run() -> None:
    """Open the full-schematic component overview and search browser."""
    _run_component_window(selected_component_only=False)


def run_selected_component() -> None:
    """Open catalogue details for exactly one selected linked schematic symbol."""
    _run_component_window(selected_component_only=True)
