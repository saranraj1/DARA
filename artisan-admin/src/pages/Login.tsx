import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Terminal, Lock, AlertCircle } from "lucide-react";
import { api } from "@/lib/api";

export default function Login() {
  const navigate = useNavigate();
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [orgId, setOrgId] = useState("default");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!username.trim() || !password) {
      setError("Username and password are required.");
      return;
    }

    setLoading(true);
    try {
      await api.login(username.trim(), password, orgId.trim() || "default");
      navigate("/", { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-background text-foreground flex items-center justify-center p-6 scanlines">
      <div className="w-full max-w-md border border-border bg-surface-1 relative">
        <div className="absolute top-0 left-0 w-2.5 h-2.5 border-t border-l border-primary" />
        <div className="absolute bottom-0 right-0 w-2.5 h-2.5 border-b border-r border-primary" />

        <div className="px-6 py-5 border-b border-border flex items-center gap-3">
          <div className="w-8 h-8 border border-primary/60 bg-background grid place-items-center">
            <Terminal className="w-4 h-4 text-primary" />
          </div>
          <div>
            <h1 className="font-mono text-base font-bold tracking-tight text-foreground">
              DARA // operator login
            </h1>
            <p className="label-mono text-[10px]">
              distributed architecture root-cause agent
            </p>
          </div>
        </div>

        <form onSubmit={handleSubmit} className="p-6 space-y-4 font-mono text-xs">
          {error && (
            <div
              role="alert"
              className="flex items-start gap-2 border border-signal-err/50 bg-signal-err/10 text-signal-err px-3 py-2 text-[11px]"
            >
              <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <label className="block space-y-1.5">
            <span className="label-mono block">username</span>
            <input
              type="text"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="w-full bg-surface-2 border border-border px-3 py-2 text-foreground focus:outline-none focus:border-primary"
              placeholder="admin"
              required
            />
          </label>

          <label className="block space-y-1.5">
            <span className="label-mono block">password</span>
            <input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full bg-surface-2 border border-border px-3 py-2 text-foreground focus:outline-none focus:border-primary"
              placeholder="••••••••"
              required
            />
          </label>

          <label className="block space-y-1.5">
            <span className="label-mono block">organization</span>
            <input
              type="text"
              value={orgId}
              onChange={(e) => setOrgId(e.target.value)}
              className="w-full bg-surface-2 border border-border px-3 py-2 text-foreground focus:outline-none focus:border-primary"
              placeholder="default"
            />
          </label>

          <button
            type="submit"
            disabled={loading}
            className="w-full py-2.5 border border-primary bg-primary/10 text-primary hover:bg-primary/20 transition-colors uppercase tracking-wider font-semibold flex items-center justify-center gap-2 disabled:opacity-50"
          >
            <Lock className="w-3.5 h-3.5" />
            {loading ? "authenticating..." : "sign in with jwt"}
          </button>

          <div className="pt-3 border-t border-border flex items-center justify-between text-[11px] text-muted-foreground">
            <span>offline preview?</span>
            <button
              type="button"
              onClick={() => navigate("/?demo=true")}
              className="text-primary hover:underline"
            >
              open demo mode (?demo=true) →
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
