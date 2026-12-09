import { useEffect } from "react";
import { Navigate, Outlet, useNavigate } from "react-router-dom";
import { Sidebar } from "@/components/Sidebar";
import { isAuthenticated, isDemoMode } from "@/lib/api";

export function AppLayout() {
  const navigate = useNavigate();

  useEffect(() => {
    const onExpired = () => {
      if (!isDemoMode()) {
        navigate("/login", { replace: true });
      }
    };
    window.addEventListener("dara:auth-expired", onExpired);
    return () => window.removeEventListener("dara:auth-expired", onExpired);
  }, [navigate]);

  if (!isAuthenticated() && !isDemoMode()) {
    return <Navigate to="/login" replace />;
  }

  return (
    <div className="flex min-h-screen w-full bg-background">
      <Sidebar />
      <main className="flex-1 min-w-0 scanlines">
        <Outlet />
      </main>
    </div>
  );
}
