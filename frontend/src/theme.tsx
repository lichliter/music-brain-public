import { Theme } from "@radix-ui/themes";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

export type ColorScheme = "dark" | "light";

const STORAGE_KEY = "music-brain-theme";

interface ThemeValue {
  theme: ColorScheme;
  toggle: () => void;
}

const ThemeMode = createContext<ThemeValue>({ theme: "dark", toggle: () => undefined });

export function useColorScheme(): ThemeValue {
  return useContext(ThemeMode);
}

function storedTheme(): ColorScheme {
  try {
    return localStorage.getItem(STORAGE_KEY) === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setTheme] = useState<ColorScheme>(storedTheme);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, theme);
    } catch {
      /* ignore blocked storage */
    }
    document.documentElement.classList.remove("light", "dark");
    document.documentElement.classList.add(theme);
    document.documentElement.style.colorScheme = theme;
    const background = theme === "light" ? "#f8f8f8" : "#101012";
    document.documentElement.style.backgroundColor = background;
    document.body.style.backgroundColor = background;
  }, [theme]);

  return (
    <ThemeMode.Provider
      value={{
        theme,
        toggle: () => setTheme((current) => (current === "dark" ? "light" : "dark")),
      }}
    >
      <Theme
        appearance={theme}
        accentColor="orange"
        grayColor="gray"
        radius="large"
        scaling="100%"
        panelBackground="solid"
        style={{ minHeight: "100vh", background: "var(--mb-ground)" }}
      >
        {children}
      </Theme>
    </ThemeMode.Provider>
  );
}
