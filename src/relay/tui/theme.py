"""Relay's colours: the app theme and one colour per provider."""

from textual.theme import Theme

from relay.core.events import Provider

PROVIDER_COLORS: dict[Provider, str] = {"claude": "#d97757", "codex": "#56c2b3"}

RELAY_THEME = Theme(
    name="relay",
    primary="#8c9eff",
    secondary="#7a8499",
    accent="#8c9eff",
    foreground="#d6dae3",
    background="#0f1115",
    surface="#15181e",
    panel="#1c2028",
    success="#7cc795",
    warning="#e6b562",
    error="#ef6f78",
    dark=True,
    variables={
        # Solid colours rather than Textual's default "auto 60%", which only CSS can resolve;
        # the status bar and chat use these in styled text too.
        "text-muted": "#8b93a1",
        "text-disabled": "#525a68",
        "block-cursor-background": "#2a3150",
        "block-cursor-foreground": "#ffffff",
        "block-cursor-text-style": "bold",
        "block-cursor-blurred-background": "#232838",
        "input-selection-background": "#8c9eff 35%",
        "scrollbar": "#2a2f3a",
        "scrollbar-hover": "#3a4050",
        "scrollbar-active": "#8c9eff",
        "scrollbar-background": "#0f1115",
        "scrollbar-background-hover": "#0f1115",
        "scrollbar-background-active": "#0f1115",
        "scrollbar-corner-color": "#0f1115",
        "footer-background": "#15181e",
    },
)
