"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { BarChart3, Bot, Building2, ChevronRight, CreditCard, Inbox, LayoutDashboard, LogOut, Menu, PanelLeftClose, PanelLeftOpen, Settings, Sparkles, Wallet, X } from "lucide-react";
import { api } from "@/lib/api";
import { useLanguage, type I18nKey } from "@/lib/i18n";
import { CommunityLinks } from "@/components/community-links";
import { ThemeSwitcher } from "@/components/theme-switcher";
import { appShellExtensions } from "@/lib/extensions/app-shell";
import type { User } from "@/types";

const navigation: { href: string; labelKey: I18nKey; icon: typeof LayoutDashboard }[] = [
  { href: "/", labelKey: "nav.home", icon: LayoutDashboard },
  { href: "/clients", labelKey: "nav.clients", icon: Building2 },
  { href: "/agents", labelKey: "nav.agents", icon: Bot },
  { href: "/inbox", labelKey: "nav.inbox", icon: Inbox },
  { href: "/reports", labelKey: "nav.reports", icon: BarChart3 },
];
// Settings closes the list, after whatever a deployment adds.
const settingsEntry = { href: "/settings", labelKey: "nav.settings" as I18nKey, icon: Settings };

// The sidebar can fold to its icons; the choice is kept per browser.
const COLLAPSED_KEY = "nauvix.sidebar.collapsed";

// Extra path prefixes served without a session (comma-separated, baked at
// build). Lets a deployment add public pages without patching the shell.
const EXTRA_PUBLIC_PATHS = (process.env.NEXT_PUBLIC_PUBLIC_PATHS || "")
  .split(",")
  .map((path) => path.trim())
  .filter(Boolean);

const EXTRA_NAV_ICONS: Record<string, typeof LayoutDashboard> = {
  wallet: Wallet,
  "credit-card": CreditCard,
  billing: Wallet,
  sparkles: Sparkles,
};

// Extra sidebar links (comma-separated `label|href|icon`, baked at build). Lets a
// deployment add nav entries without patching the shell; icon falls back to Wallet.
const EXTRA_NAV = (process.env.NEXT_PUBLIC_EXTRA_NAV || "")
  .split(",")
  .map((entry) => entry.trim())
  .filter(Boolean)
  .map((entry) => {
    const [label, href, icon] = entry.split("|").map((part) => (part || "").trim());
    return { label, href, icon: EXTRA_NAV_ICONS[icon] || Wallet };
  })
  .filter((item) => item.label && item.href);

function matchesSection(pathname: string, href: string) {
  return pathname === href || (href !== "/" && pathname.startsWith(`${href}/`));
}

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { t, lang } = useLanguage();
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(pathname !== "/login");
  const [mobileOpen, setMobileOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const mobileMenu = useRef<HTMLButtonElement>(null);
  const closeMenu = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    try { setCollapsed(localStorage.getItem(COLLAPSED_KEY) === "1"); } catch {}
  }, []);
  useEffect(() => {
    if (!mobileOpen) return;
    closeMenu.current?.focus();
    function dismiss(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      setMobileOpen(false);
      mobileMenu.current?.focus();
    }
    window.addEventListener("keydown", dismiss);
    return () => window.removeEventListener("keydown", dismiss);
  }, [mobileOpen]);
  function toggleCollapsed() {
    const next = !collapsed;
    setCollapsed(next);
    try { localStorage.setItem(COLLAPSED_KEY, next ? "1" : "0"); } catch {}
  }
  const isLogin = pathname === "/login";
  const isPortal = pathname.startsWith("/portal/");
  const isWidget = pathname.startsWith("/widget/");
  const isExtraPublic = EXTRA_PUBLIC_PATHS.some(
    (path) => pathname === path || pathname.startsWith(`${path}/`),
  );
  const isBare = isLogin || isPortal || isWidget || isExtraPublic;

  // Check the session on entry and revalidate it on every navigation, without
  // taking the shell off screen to do it: `loading` starts true and is only ever
  // cleared, so the full-screen loader covers the first render and nothing more.
  // Once a user is known, navigating keeps the sidebar and the page mounted while
  // the check runs in the background. Losing the session clears the user, which
  // puts the loader back up until the redirect lands.
  useEffect(() => {
    if (isBare) { setLoading(false); setUser(null); return; }
    let cancelled = false;
    api<User>("/auth/me")
      .then((current) => { if (!cancelled) setUser(current); })
      .catch(() => { if (!cancelled) { setUser(null); router.replace("/login"); } })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [isBare, pathname, router]);

  async function logout() {
    await api("/auth/logout", { method: "POST" });
    // The shell lives in the root layout and survives client-side navigation, so
    // the signed-out identity has to be dropped explicitly.
    setUser(null);
    router.push("/login");
    router.refresh();
  }

  if (isBare) return <>{children}</>;
  if (loading || !user) return <div className="app-loader" role="status"><span className="nauvix-icon"><img src="/brand/nauvix-logo-original.png" alt="" /></span><span>{t("shell.loading")}</span></div>;

  const workspaceLabel = <div className="workspace-identity">{user.agency.logo_url ? <img src={user.agency.logo_url} alt="" /> : <span className="workspace-symbol"><Building2 size={15} /></span>}<span>{user.agency.name}</span></div>;
  const WorkspaceLabel = appShellExtensions.WorkspaceLabel;
  const navItems = [
    ...navigation.map((item) => ({ ...item, label: t(item.labelKey) })),
    ...EXTRA_NAV,
    ...(appShellExtensions.extraNav?.(lang) ?? []),
    { ...settingsEntry, label: t(settingsEntry.labelKey) },
  ];
  const current = navItems
    .filter((item) => matchesSection(pathname, item.href))
    .sort((a, b) => b.href.length - a.href.length)[0];

  return (
    <div className={`app-layout${collapsed ? " sidebar-collapsed" : ""}`}>
      <a className="skip-link" href="#main-content">{t("shell.skipToContent")}</a>
      {mobileOpen && <div className="sidebar-overlay" onClick={() => { setMobileOpen(false); mobileMenu.current?.focus(); }} />}
      <aside id="workspace-navigation" className={`sidebar ${mobileOpen ? "sidebar-open" : ""}`}>
        <button type="button" className="sidebar-toggle" onClick={toggleCollapsed} aria-label={collapsed ? t("shell.expandMenu") : t("shell.collapseMenu")} title={collapsed ? t("shell.expandMenu") : t("shell.collapseMenu")}>{collapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}</button>
        <div className="brand-row">
          <Link href="/" className="brand"><span className="nauvix-icon"><img src="/brand/nauvix-logo-original.png" alt="" /></span><span>Nauvix</span></Link>
          <button ref={closeMenu} className="sidebar-close" onClick={() => { setMobileOpen(false); mobileMenu.current?.focus(); }} aria-label={t("shell.closeMenu")}><X /></button>
        </div>
        <nav aria-label={t("nav.section")}>
          <span className="nav-label">{t("nav.section")}</span>
          {navItems.map((item) => {
            const Icon = item.icon;
            const active = item === current;
            return <Link key={item.href} href={item.href} className={active ? "active" : ""} aria-current={active ? "page" : undefined} aria-label={item.label} title={item.label} onClick={() => setMobileOpen(false)}><Icon size={16} /><span>{item.label}</span></Link>;
          })}
        </nav>
        <div className="sidebar-bottom">
          <CommunityLinks onNavigate={() => setMobileOpen(false)} />
          <div className="sidebar-foot">
            <div className="user-avatar">{user.name.slice(0, 1).toUpperCase()}</div>
            <div className="user-meta"><strong>{user.name}</strong><span>{user.email}</span></div>
            <button className="icon-button inverse" onClick={logout} title={t("shell.logout")}><LogOut size={17} /></button>
          </div>
        </div>
      </aside>
      <div className="main-content">
        <header className="workspace-topbar">
          <div className="workspace-context">
            <button ref={mobileMenu} type="button" className="mobile-menu" onClick={() => setMobileOpen(true)} aria-expanded={mobileOpen} aria-controls="workspace-navigation" aria-label={t("shell.openMenu")}><Menu size={19} /></button>
            {WorkspaceLabel ? <WorkspaceLabel user={user}>{workspaceLabel}</WorkspaceLabel> : workspaceLabel}
            {current && <><ChevronRight size={14} className="workspace-divider" aria-hidden="true" /><span className="workspace-section">{current.label}</span></>}
          </div>
          <ThemeSwitcher compact />
        </header>
        <main id="main-content" tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
