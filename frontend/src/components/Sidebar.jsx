import { NavLink } from "react-router-dom";
import {
  LayoutDashboard,
  GitMerge,
  Settings,
  Menu,
  X,
  Shield,
  Monitor,
  Stethoscope,
  HeartPulse,
  Gauge,
  ScrollText,
  LogOut,
  Download,
  Upload,
  Info,
} from "lucide-react";
import { useState } from "react";
import { useAuth } from "../context/AuthContext";

const sections = [
  {
    title: "Overview",
    items: [{ to: "/", label: "Dashboard", icon: LayoutDashboard }],
  },
  {
    title: "Storage",
    items: [
      { to: "/nfs/client", label: "Client Mounts", icon: Download },
      { to: "/nfs/exports", label: "Server Exports", icon: Upload },
      { to: "/mergerfs", label: "MergerFS", icon: GitMerge },
    ],
  },
  {
    title: "Network",
    items: [
      { to: "/vpn", label: "VPN Tunnel", icon: Shield },
      { to: "/monitor", label: "Server Monitor", icon: Monitor },
    ],
  },
  {
    title: "System",
    items: [
      { to: "/diagnostics", label: "Diagnostics", icon: Stethoscope },
      { to: "/health", label: "Server Health", icon: HeartPulse },
      { to: "/benchmark", label: "Benchmark", icon: Gauge },
      { to: "/logs", label: "Logs", icon: ScrollText },
    ],
  },
  {
    title: "Admin",
    items: [
      { to: "/settings", label: "Settings", icon: Settings },
      { to: "/about", label: "About", icon: Info },
    ],
  },
];

export default function Sidebar() {
  const [mobileOpen, setMobileOpen] = useState(false);
  const { user, logout } = useAuth();

  const linkClass = ({ isActive }) =>
    `adm-nav-item ${isActive ? "adm-nav-active" : ""}`;

  const sidebarContent = (
    <>
      {/* Logo */}
      <div className="adm-brand">
        <img src="/favicon.svg" alt="NFS Manager" className="w-8 h-8" />
        <div>
          <h1>NFS Manager</h1>
          <p>MergerFS & UnionFS</p>
        </div>
      </div>

      {/* Navigation */}
      <nav className="flex-1 overflow-y-auto">
        {sections.map((section) => (
          <div key={section.title}>
            <p className="adm-nav-section">{section.title}</p>
            <div className="adm-nav-group">
              {section.items.map(({ to, label, icon: Icon }) => (
                <NavLink
                  key={to}
                  to={to}
                  end={to === "/"}
                  className={linkClass}
                  onClick={() => setMobileOpen(false)}
                >
                  <Icon />
                  <span>{label}</span>
                </NavLink>
              ))}
            </div>
          </div>
        ))}
      </nav>

      {/* Logout & version */}
      <div className="adm-sidebar-footer">
        {user && (
          <button
            onClick={logout}
            title={`Logout (${user.display_name || user.username})`}
            className="adm-logout adm-keep"
          >
            <LogOut />
            <span>Logout</span>
          </button>
        )}
        <span className="adm-version-badge">v1.0.0</span>
      </div>
    </>
  );

  return (
    <>
      {/* Mobile toggle */}
      <button
        onClick={() => setMobileOpen(!mobileOpen)}
        className="lg:hidden fixed top-4 left-4 z-50 p-2 rounded-lg bg-nfs-input text-nfs-text"
      >
        {mobileOpen ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
      </button>

      {/* Mobile overlay */}
      {mobileOpen && (
        <div
          className="lg:hidden fixed inset-0 bg-black/50 z-30"
          onClick={() => setMobileOpen(false)}
        />
      )}

      {/* Sidebar */}
      <aside
        className={`adm-sidebar fixed lg:relative z-40 h-full bg-nfs-bg-dark border-r border-nfs-border flex flex-col transition-transform duration-200 ${
          mobileOpen ? "translate-x-0" : "-translate-x-full lg:translate-x-0"
        }`}
      >
        {sidebarContent}
      </aside>
    </>
  );
}
