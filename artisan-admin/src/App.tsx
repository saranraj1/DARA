import { lazy, Suspense } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { Toaster as Sonner } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AppLayout } from "./components/AppLayout";

const Dashboard = lazy(() => import("./pages/Dashboard"));
const Errors = lazy(() => import("./pages/Errors"));
const Fixes = lazy(() => import("./pages/Fixes"));
const Patterns = lazy(() => import("./pages/Patterns"));
const Strategy = lazy(() => import("./pages/Strategy"));
const Topology = lazy(() => import("./pages/Topology"));
const Audit = lazy(() => import("./pages/Audit"));
const Login = lazy(() => import("./pages/Login"));
const NotFound = lazy(() => import("./pages/NotFound"));

const queryClient = new QueryClient();

const RouteFallback = () => (
  <div className="flex min-h-[240px] items-center justify-center font-mono text-xs text-muted-foreground">
    Loading console module...
  </div>
);

const App = () => (
  <QueryClientProvider client={queryClient}>
    <TooltipProvider delayDuration={150}>
      <Sonner
        theme="dark"
        position="bottom-right"
        toastOptions={{
          className: "!font-mono !text-[12px] !bg-surface-1 !border !border-border !rounded-none !text-foreground",
        }}
      />
      <BrowserRouter>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route element={<AppLayout />}>
              <Route path="/" element={<Dashboard />} />
              <Route path="/errors" element={<Errors />} />
              <Route path="/fixes" element={<Fixes />} />
              <Route path="/patterns" element={<Patterns />} />
              <Route path="/strategy" element={<Strategy />} />
              <Route path="/topology" element={<Topology />} />
              <Route path="/audit" element={<Audit />} />
            </Route>
            <Route path="*" element={<NotFound />} />
          </Routes>
        </Suspense>
      </BrowserRouter>
    </TooltipProvider>
  </QueryClientProvider>
);

export default App;
