import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { NuqsTestingAdapter } from "nuqs/adapters/testing";
import { afterEach, describe, expect, it, vi } from "vitest";

import SubscriptionsPage from "./page";

vi.mock("@/app/(dashboard)/hooks/useAuthorized", () => ({
  default: () => ({ token: "test-session", userRole: "proxy_admin", userId: "admin" }),
}));

function renderSubscriptions() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <NuqsTestingAdapter>
        <SubscriptionsPage />
      </NuqsTestingAdapter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("AI Subscriptions", () => {
  it("offers subscription costs when the gateway routes are missing", async () => {
    vi.stubGlobal("fetch", async () => Response.json({ detail: "Not Found" }, { status: 404 }));

    renderSubscriptions();

    expect(await screen.findByText("Subscription gateway unavailable")).toBeVisible();
    expect(screen.getByRole("link", { name: "View subscription costs" })).toHaveAttribute("href", "/ui/usage");
    expect(screen.queryByText("DeerFlow gateway")).not.toBeInTheDocument();
  });

  it("shows the account controls when the account loads and only the overview route is missing", async () => {
    vi.stubGlobal("fetch", async (url: string) =>
      url.endsWith("/account")
        ? Response.json({ account: { connected: false } })
        : Response.json({ detail: "Not Found" }, { status: 404 }),
    );

    renderSubscriptions();

    expect(await screen.findByRole("button", { name: "Sign in with OpenAI" })).toBeVisible();
    expect(screen.queryByText("Subscription gateway unavailable")).not.toBeInTheDocument();
  });
});
