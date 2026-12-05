"use client";

import { Monitor, Moon, Sun } from "lucide-react";
import { useT, type I18nKey } from "@/lib/i18n";
import { useTheme, type ThemePreference } from "@/lib/theme";

const ORDER: ThemePreference[] = ["system", "light", "dark"];
const OPTIONS: Record<ThemePreference, { labelKey: I18nKey; icon: typeof Sun }> = {
  system: { labelKey: "shell.themeSystem", icon: Monitor },
  light: { labelKey: "shell.themeLight", icon: Sun },
  dark: { labelKey: "shell.themeDark", icon: Moon },
};

export function ThemeSwitcher({ compact = false }: { compact?: boolean }) {
  const t = useT();
  const { preference, setTheme } = useTheme();
  const { labelKey, icon: Icon } = OPTIONS[preference];
  const next = ORDER[(ORDER.indexOf(preference) + 1) % ORDER.length];
  const control = (
    <button type="button" className={compact ? "workspace-theme" : "pref-cycle"} onClick={() => setTheme(next)} title={t(OPTIONS[next].labelKey)} aria-label={`${t("shell.theme")}: ${t(labelKey)}`}>
      <Icon size={15} aria-hidden="true" /><span>{t(labelKey)}</span>
    </button>
  );
  return compact ? control : <div className="pref-row"><span><Sun size={14} />{t("shell.theme")}</span>{control}</div>;
}
