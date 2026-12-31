import { useRoute } from "./lib/route";
import { useTheme } from "./lib/theme";
import { ToastProvider } from "./components/ui";
import { SessionsScreen } from "./screens/Sessions";
import { SessionScreen } from "./screens/Session";
import { StatsScreen } from "./screens/Stats";

export function App() {
  const route = useRoute();
  const [theme, toggleTheme] = useTheme();
  return (
    <ToastProvider>
      {route.name === "session" ? (
        <SessionScreen key={route.id} id={route.id} tab={route.tab} theme={theme} toggleTheme={toggleTheme} />
      ) : route.name === "stats" ? (
        <StatsScreen theme={theme} toggleTheme={toggleTheme} />
      ) : (
        <SessionsScreen theme={theme} toggleTheme={toggleTheme} />
      )}
    </ToastProvider>
  );
}
