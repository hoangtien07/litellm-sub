import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import SubscriptionsPage from "./page";

const session = vi.hoisted(() => ({ role: "proxy_admin" }));
vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({
  default: () => ({ accessToken: "test-session", userRole: session.role, userId: "admin" }),
}));

function renderSubscriptions() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SubscriptionsPage />
    </QueryClientProvider>,
  );
}

const login = {
  attempt_id: "attempt",
  code: "sample-code",
  verification_url: "https://auth.openai.com/codex/device",
  expires_at: 4_102_444_800,
  interval: 60,
};

function readAction(body: BodyInit | null | undefined): { action?: string; attempt_id?: string } {
  return typeof body === "string" ? JSON.parse(body) : {};
}

afterEach(() => {
  vi.unstubAllGlobals();
  session.role = "proxy_admin";
});

describe("AI Subscriptions", () => {
  it("connects through the LiteLLM device flow and displays the provider's usage limits", async () => {
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      if (url.endsWith("/chatgpt/subscription/usage")) {
        return Response.json({ plan: "Plus", windows: [{ used_percent: 25, limit_window_seconds: 18_000 }] });
      }
      if (!url.endsWith("/chatgpt/subscription")) return Response.json({}, { status: 404 });
      const body = readAction(init?.body);
      if (body.action === "connect") return Response.json({ connected: false, login });
      if (body.action === "poll" && body.attempt_id === login.attempt_id) return Response.json({ connected: true });
      return Response.json({ connected: false });
    });
    const user = userEvent.setup();
    renderSubscriptions();

    await user.click(await screen.findByRole("button", { name: "Sign in with OpenAI" }));
    expect(await screen.findByText(login.code)).toBeVisible();
    expect(screen.getByRole("link", { name: "Open OpenAI" })).toHaveAttribute("href", login.verification_url);
    await user.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText("Connected")).toBeVisible();
    expect(await screen.findByRole("progressbar", { name: /25% used/ })).toHaveAttribute("value", "25");
    expect(screen.queryByText(login.code)).not.toBeInTheDocument();
  });

  it("keeps the account connected when usage limits are unavailable", async () => {
    vi.stubGlobal("fetch", async (url: string) =>
      url.endsWith("/chatgpt/subscription/usage")
        ? Response.json({ detail: "Limits temporarily unavailable" }, { status: 502 })
        : Response.json({ connected: true, email: "admin@example.test" }),
    );
    renderSubscriptions();

    expect(await screen.findByRole("alert")).toHaveTextContent("Limits temporarily unavailable");
    expect(screen.getByText("admin@example.test")).toBeVisible();
    expect(screen.getByRole("link", { name: "View subscription costs" })).toHaveAttribute("href", "/ui/usage");
  });

  it("does not request subscription data for a non-admin", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    session.role = "internal_user";
    renderSubscriptions();

    expect(await screen.findByRole("alert")).toHaveTextContent("Only proxy admins");
    expect(fetch).not.toHaveBeenCalled();
  });
});
