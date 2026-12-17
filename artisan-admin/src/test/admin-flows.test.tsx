import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import Login from "@/pages/Login";
import Fixes from "@/pages/Fixes";
import Errors from "@/pages/Errors";
import Dashboard from "@/pages/Dashboard";
import { api, clearAuthSession, isAuthenticated, setAuthSession } from "@/lib/api";

// Silence Recharts ResizeObserver noise in jsdom
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
window.ResizeObserver = ResizeObserverStub;

describe("artisan-admin workflows", () => {
  beforeEach(() => {
    clearAuthSession();
    vi.restoreAllMocks();
    window.history.replaceState({}, "", "/");
  });

  it("Login page submits JWT login and navigates on success", async () => {
    const loginSpy = vi.spyOn(api, "login").mockResolvedValue({
      access_token: "tok-abc",
      refresh_token: "ref-xyz",
      token_type: "bearer",
      expires_in: 3600,
      username: "admin",
      org_id: "default",
      role: "admin",
    });

    render(
      <MemoryRouter initialEntries={["/login"]}>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/" element={<div>dashboard-home</div>} />
        </Routes>
      </MemoryRouter>,
    );

    fireEvent.change(screen.getByPlaceholderText("••••••••"), { target: { value: "supersecret" } });
    fireEvent.click(screen.getByRole("button", { name: /sign in with jwt/i }));

    await waitFor(() => {
      expect(loginSpy).toHaveBeenCalledWith("dara", "supersecret", "default");
      expect(screen.getByText("dashboard-home")).toBeInTheDocument();
    });
  });

  it("Dashboard avoids NaN% resolution when total errors is 0", async () => {
    vi.spyOn(api, "stats").mockResolvedValue({
      total_errors: 0,
      fixed: 0,
      pending: 0,
      escalated: 0,
      avg_confidence: 0,
    });
    vi.spyOn(api, "throughput").mockResolvedValue({ buckets: [] });
    vi.spyOn(api, "errorsByClass").mockResolvedValue({ items: [] });
    vi.spyOn(api, "errors").mockResolvedValue({ total: 0, page: 1, page_size: 5, items: [] });
    vi.spyOn(api, "health").mockResolvedValue({ status: "ok" });
    vi.spyOn(api, "subscribeEvents").mockReturnValue(() => {});

    render(
      <MemoryRouter>
        <Dashboard />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText("0% resolution")).toBeInTheDocument();
    });
    expect(screen.queryByText(/NaN%/)).not.toBeInTheDocument();
  });

  it("Fixes enforces non-empty rejection reason via modal and reverts optimistic outcome on error", async () => {
    setAuthSession({ access_token: "jwt-1", username: "alice", org_id: "default", role: "admin" });

    vi.spyOn(api, "fixes").mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 50,
      items: [
        {
          id: "11111111-1111-1111-1111-111111111111",
          error_id: "22222222-2222-2222-2222-222222222222",
          error_class: "null_reference",
          strategy: "llm_single_file",
          confidence: 0.91,
          outcome: "pending",
          pr_url: null,
          files_changed: ["app/service.py"],
          created_at: new Date().toISOString(),
          validation_pass: true,
        },
      ],
    });
    vi.spyOn(api, "subscribeEvents").mockReturnValue(() => {});
    const rejectSpy = vi.spyOn(api, "rejectFix").mockRejectedValue(new Error("500 Internal Server Error"));

    render(
      <MemoryRouter>
        <Fixes />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText("null_reference")).toBeInTheDocument();
    });

    // Click reject button in table row -> opens modal requiring reason
    fireEvent.click(screen.getByRole("button", { name: /^reject$/i }));
    const confirmBtn = screen.getByRole("button", { name: /confirm reject/i });
    expect(confirmBtn).toBeDisabled();

    // Enter reason & confirm -> API rejects -> outcome reverts back to pending
    fireEvent.change(screen.getByPlaceholderText(/Null check misses/i), {
      target: { value: "Breaks retry invariant" },
    });
    expect(confirmBtn).not.toBeDisabled();
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(rejectSpy).toHaveBeenCalledWith("11111111-1111-1111-1111-111111111111", "Breaks retry invariant");
      expect(screen.getAllByText("pending").length).toBeGreaterThan(0);
    });
  });

  it("Errors triggers backend re-analyse action for pending error", async () => {
    setAuthSession({ access_token: "jwt-1", username: "alice", org_id: "default", role: "admin" });

    vi.spyOn(api, "errors").mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 50,
      items: [
        {
          id: "33333333-3333-3333-3333-333333333333",
          error_class: "KeyError",
          message: "missing key user_id",
          service: "auth-svc",
          severity: "high",
          status: "pending",
          created_at: new Date().toISOString(),
        },
      ],
    });
    vi.spyOn(api, "subscribeEvents").mockReturnValue(() => {});
    const analyseSpy = vi.spyOn(api, "analyseError").mockResolvedValue({
      status: "queued",
      error_id: "33333333-3333-3333-3333-333333333333",
      task_id: "task-123",
    });

    render(
      <MemoryRouter>
        <Errors />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText("KeyError")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /analyse/i }));
    await waitFor(() => {
      expect(analyseSpy).toHaveBeenCalledWith("33333333-3333-3333-3333-333333333333");
    });
  });

  it("clears expired JWT session cleanly before mounting dashboard shell", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => {
        store.set(k, String(v));
      },
      removeItem: (k: string) => {
        store.delete(k);
      },
    });

    const expiredPayload = btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) - 60 }))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    const expiredJwt = `eyJhbGciOiJIUzI1NiJ9.${expiredPayload}.sig`;

    setAuthSession({
      access_token: expiredJwt,
      refresh_token: expiredJwt,
      username: "admin",
      org_id: "default",
      role: "admin",
    });

    expect(store.get("dara.access_token")).toBe(expiredJwt);
    expect(isAuthenticated()).toBe(false);
    expect(store.get("dara.access_token")).toBeUndefined();
  });

  it("renders Verification & Telemetry Drawer in Fixes and Errors details", async () => {
    setAuthSession({ access_token: "jwt-1", username: "alice", org_id: "default", role: "admin" });

    vi.spyOn(api, "fixes").mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 50,
      items: [
        {
          id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
          error_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
          error_class: "ZeroDivisionError",
          strategy: "logic_error",
          confidence: 0.94,
          outcome: "pending",
          pr_url: "https://github.com/saranraj1/dara-sandbox-target/pull/7",
          files_changed: ["src/calc.py"],
          created_at: new Date().toISOString(),
          validation_pass: true,
          sandbox_used_docker: true,
          repro_verified: true,
          sandbox_iterations: 2,
          guard_findings: [{ code: "SPEC001", message: "Broad except blocked", line: 12 }],
          stage_durations: { context_ms: 120, validation_ms: 8500, total_ms: 9100 },
        },
      ],
    });
    vi.spyOn(api, "fixDetail").mockResolvedValue({
      id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
      error_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
      error_class: "ZeroDivisionError",
      strategy: "logic_error",
      confidence: 0.94,
      outcome: "pending",
      pr_url: "https://github.com/saranraj1/dara-sandbox-target/pull/7",
      files_changed: ["src/calc.py"],
      created_at: new Date().toISOString(),
      validation_pass: true,
      sandbox_used_docker: true,
      repro_verified: true,
      sandbox_iterations: 2,
      guard_findings: [{ code: "SPEC001", message: "Broad except blocked", line: 12 }],
      stage_durations: { context_ms: 120, validation_ms: 8500, total_ms: 9100 },
    });
    vi.spyOn(api, "subscribeEvents").mockReturnValue(() => {});

    render(
      <MemoryRouter>
        <Fixes />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText("ZeroDivisionError")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /aaaaaaaa/i }));

    await waitFor(() => {
      expect(screen.getByTestId("verification-telemetry-panel")).toBeInTheDocument();
      expect(screen.getByText("isolated container")).toBeInTheDocument();
      expect(screen.getByText("repro verified")).toBeInTheDocument();
      expect(screen.getByText("2 / 3")).toBeInTheDocument();
      expect(screen.getByText(/Broad except blocked/)).toBeInTheDocument();
      expect(screen.getByText("8.50s")).toBeInTheDocument();
    });
  });
});
