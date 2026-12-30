import { useCallback, useEffect, useState } from "react";

export type ThemePreference = "system" | "light" | "dark";

function readStoredScheme(): ThemePreference {
  try {
    const val = localStorage.getItem("color-scheme");
    if (val === "light" || val === "dark") return val;
  } catch {
    // ignore storage errors
  }
  return "system";
}

function getSystemScheme(): "light" | "dark" {
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applySchemeMeta(pref: ThemePreference) {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  if (meta) {
    meta.content = pref === "system" ? "light dark" : pref;
  }
}

export function useTheme() {
  const [preference, setPreference] = useState<ThemePreference>(() => readStoredScheme());
  const [systemScheme, setSystemScheme] = useState<"light" | "dark">(() => getSystemScheme());

  useEffect(() => {
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = (e: MediaQueryListEvent) => {
      setSystemScheme(e.matches ? "dark" : "light");
    };
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    applySchemeMeta(preference);
  }, [preference]);

  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === "color-scheme") {
        const next = e.newValue === "light" || e.newValue === "dark" ? e.newValue : "system";
        setPreference(next);
        applySchemeMeta(next);
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  const resolved: "light" | "dark" = preference === "system" ? systemScheme : preference;

  const setTheme = useCallback((next: ThemePreference) => {
    setPreference(next);
    applySchemeMeta(next);
    try {
      if (next === "system") {
        localStorage.removeItem("color-scheme");
      } else {
        localStorage.setItem("color-scheme", next);
      }
    } catch {
      // ignore storage quota/blocked errors; theme still applies visually
    }
  }, []);

  /**
   * Two-state comfort toggle following Modern Web Guidance:
   * Toggles to the opposite of the currently rendered scheme;
   * if that matches system preference, removes override to follow OS again.
   */
  const toggleTheme = useCallback(() => {
    const target: "light" | "dark" = resolved === "dark" ? "light" : "dark";
    setTheme(target === systemScheme ? "system" : target);
  }, [resolved, systemScheme, setTheme]);

  return { preference, resolved, systemScheme, setTheme, toggleTheme };
}
