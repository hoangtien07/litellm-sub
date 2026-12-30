"use client";

import { ApiError, createApiClient } from "@/lib/http/client";
import { uiHref } from "@/utils/uiHref";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery } from "@tanstack/react-query";
import { createParser, parseAsStringLiteral, useQueryStates } from "nuqs";
import { Wallet, RefreshCw, ExternalLink } from "lucide-react";
import { toast } from "sonner";
import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { isProxyAdminRole } from "@/utils/roles";
import { PageContent } from "@/components/shared/Page";
import { PageHeader, PageHeaderTitle, PageHeaderDescription } from "@/components/shared/PageHeader";
import { Button } from "@/components/ui/button";
import { Card, CardHeader, CardTitle, CardContent, CardDescription, CardAction } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
  DialogTrigger,
  DialogClose,
} from "@/components/ui/dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

const periods = ["1", "7", "30", "90"] as const;
const filters = {
  days: parseAsStringLiteral(periods).withDefault("7"),
  usagePage: createParser({
    parse: (value) => (/^[1-9]\d*$/.test(value) && Number(value) <= 100000 ? Number(value) : null),
    serialize: String,
  }).withDefault(1),
};
const limits = { rpm_limit: 1000000, tpm_limit: 1000000000, max_parallel_requests: 10000 };
type Settings = { target: string } & Record<keyof typeof limits, number>;
type Overview = {
  key: Settings & { blocked: boolean };
  models: Record<string, string>;
  usage: Record<"requests" | "tokens" | "errors", number>;
  rows: {
    started: number;
    model: string;
    model_group: string;
    status: string;
    prompt_tokens: number;
    completion_tokens: number;
    total_tokens: number;
    request_duration_ms: number;
  }[];
};
type Account = {
  account: { connected: boolean; email?: string; expires?: number; refreshable?: boolean };
  login?: { code: string; until: number };
  error?: string;
};
type Quota = { plan?: string; windows?: { used: number; seconds: number; reset: number }[] };
const time = (seconds: number) => new Date(seconds * 1000).toLocaleString();

const client = createApiClient({ getBaseUrl: () => uiHref("subscriptions/api/") });
const metrics = ["requests", "tokens", "errors"] as const;
const columns = ["time", "target", "status", "input", "output", "tokens", "latency"] as const;
function api<T>(token: string, path: string, body?: object) {
  return client.request<T>(body ? "POST" : "GET", path, {
    redirect: "error",
    headers: { "X-EWCP": "subscriptions", "X-EWCP-UI-Session": token },
    body,
  });
}

export default function SubscriptionsPage() {
  const { token, userRole, isViewOnly, isLoading, userId } = useAuthorized();
  const { t } = useTranslation();
  if (isLoading) return <p>{t("aiSubscriptions.loading")}</p>;
  if (!token || !isProxyAdminRole(userRole) || isViewOnly) return <p role="alert">{t("aiSubscriptions.denied")}</p>;
  return <Subscriptions token={token} user={userId} />;
}

type Props = { token: string; user: string | null };
function useSubscriptions({ token, user }: Props) {
  const privateQuery = { gcTime: 0, retry: false } as const;
  const [{ days, usagePage }, setFilters] = useQueryStates(filters, { history: "push" });
  const scope = ["ai-subscriptions", user];
  const account = useQuery({
    queryKey: [...scope, "account"],
    queryFn: () => api<Account>(token, "account"),
    refetchInterval: (q) => (q.state.data?.login ? 5000 : false),
    ...privateQuery,
  });
  const profile = account.data?.account;
  const login = account.data?.login;
  const quota = useQuery({
    queryKey: [...scope, "quota", profile?.email, profile?.expires],
    queryFn: () => api<Quota>(token, "provider-usage"),
    enabled: !!profile?.connected,
    ...privateQuery,
  });
  const overview = useQuery({
    queryKey: [...scope, days, usagePage],
    queryFn: () => api<Overview>(token, `overview?days=${days}&page=${usagePage}`),
    retry: false,
  });
  const action = useMutation({
    mutationFn: (command: "connect" | "cancel" | "disconnect") => api<Account>(token, "account/" + command, {}),
    onSuccess: async () => {
      await account.refetch();
    },
    onError: (e) => toast.error(e.message),
  });
  function refresh() {
    void overview.refetch();
    void account.refetch();
    if (profile?.connected) void quota.refetch();
  }

  const error = [account.error?.message, account.data?.error, overview.error?.message, quota.error?.message].find(
    Boolean,
  );
  const accountRouteMissing = account.error instanceof ApiError && account.error.status === 404;
  const overviewRouteMissing = overview.error instanceof ApiError && overview.error.status === 404;
  const gatewayUnavailable = accountRouteMissing && overviewRouteMissing;
  return {
    days,
    usagePage,
    setFilters,
    account,
    profile,
    login,
    quota,
    overview,
    action,
    refresh,
    error,
    gatewayUnavailable,
  };
}
type State = ReturnType<typeof useSubscriptions>;

function Subscriptions(props: Props) {
  const state = useSubscriptions(props);
  const { error, gatewayUnavailable, refresh } = state;
  const { t } = useTranslation();
  return (
    <PageContent>
      <PageHeader>
        <PageHeaderTitle>
          <Wallet />
          {t("shell.nav.items.aiSubscriptions")}
        </PageHeaderTitle>
        <PageHeaderDescription>{t("shell.pageDescriptions.aiSubscriptions")}</PageHeaderDescription>
      </PageHeader>
      {gatewayUnavailable ? (
        <Card>
          <CardHeader>
            <CardTitle>{t("aiSubscriptions.gatewayUnavailable")}</CardTitle>
            <CardDescription>{t("aiSubscriptions.gatewayUnavailableDescription")}</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-wrap items-center gap-3">
            <a href={uiHref("usage")} className="text-primary underline">
              {t("aiSubscriptions.viewSubscriptionCosts")}
            </a>
            <Button variant="outline" onClick={refresh}>
              {t("aiSubscriptions.retry")}
            </Button>
          </CardContent>
        </Card>
      ) : (
        <>
          {error && (
            <div className="flex items-center gap-3 text-destructive" role="alert">
              {error}
              <Button variant="outline" onClick={refresh}>
                {t("aiSubscriptions.retry")}
              </Button>
            </div>
          )}
          <div className="grid gap-5 xl:grid-cols-2">
            <AccountCard
              account={state.account}
              profile={state.profile}
              login={state.login}
              quota={state.quota}
              action={state.action}
            />
            <GatewayCard token={props.token} overview={state.overview} />
          </div>
          <UsageCard
            days={state.days}
            usagePage={state.usagePage}
            setFilters={state.setFilters}
            overview={state.overview}
            refresh={refresh}
          />
        </>
      )}
    </PageContent>
  );
}
function AccountCard({
  account,
  profile,
  login,
  quota,
  action,
}: Pick<State, "account" | "profile" | "login" | "quota" | "action">) {
  const { t } = useTranslation();
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("aiSubscriptions.account")}</CardTitle>
        {profile && (
          <CardAction>
            <Badge variant={profile.connected ? "default" : "secondary"}>
              {profile.connected ? t("aiSubscriptions.connected") : t("aiSubscriptions.offline")}
            </Badge>
          </CardAction>
        )}
        <CardDescription>
          {profile?.email} {quota.data?.plan}
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col items-start gap-4 text-sm">
        {account.isLoading && t("aiSubscriptions.loading")}
        {profile?.expires && (
          <p className="text-muted-foreground">
            {t("aiSubscriptions.expires", { time: time(profile.expires) })}{" "}
            {profile.refreshable && t("aiSubscriptions.refreshable")}
          </p>
        )}
        {profile?.connected && (
          <>
            {quota.data?.windows?.map((w) => (
              <div key={w.seconds} className="w-full">
                {t("aiSubscriptions.window", {
                  hours: w.seconds / 3600,
                  percent: w.used,
                  time: w.reset ? time(w.reset) : "—",
                })}
                <progress className="block w-full accent-primary" value={w.used} max={100} />
              </div>
            ))}
            <a
              className="inline-flex items-center gap-1 text-primary underline"
              href="https://chatgpt.com/codex/settings/usage"
              target="_blank"
              rel="noreferrer"
            >
              {t("aiSubscriptions.provider")}
              <ExternalLink size={14} />
            </a>
          </>
        )}
        <AccountActions login={login} profile={profile} action={action} />{" "}
      </CardContent>
    </Card>
  );
}
function AccountActions({ login, profile, action }: Pick<State, "login" | "profile" | "action">) {
  const { t } = useTranslation();
  return (
    <>
      {" "}
      {login ? (
        <>
          <p>{t("aiSubscriptions.code", { time: time(login.until) })}</p>
          <div className="flex items-center gap-3">
            <code className="rounded bg-muted px-3 py-2 text-lg">{login.code}</code>
            <Button
              variant="outline"
              onClick={() =>
                navigator.clipboard
                  .writeText(login.code)
                  .then(() => toast.success(t("aiSubscriptions.copied")))
                  .catch(() => toast.error(t("aiSubscriptions.failed")))
              }
            >
              {t("aiSubscriptions.copy")}
            </Button>
          </div>
          <div className="flex items-center gap-4">
            <a
              href="https://auth.openai.com/codex/device"
              target="_blank"
              rel="noreferrer"
              className="text-primary underline"
            >
              {t("aiSubscriptions.open")}
            </a>
            <Button variant="outline" disabled={action.isPending} onClick={() => action.mutate("cancel")}>
              {t("aiSubscriptions.cancel")}
            </Button>
          </div>
        </>
      ) : (
        profile && (
          <div className="flex flex-wrap gap-2">
            <Button disabled={action.isPending} onClick={() => action.mutate("connect")}>
              {profile.connected ? t("aiSubscriptions.change") : t("aiSubscriptions.signIn")}
            </Button>
            {profile.connected && (
              <Dialog>
                <DialogTrigger render={<Button variant="outline" disabled={action.isPending} />}>
                  {t("aiSubscriptions.disconnect")}
                </DialogTrigger>
                <DialogContent>
                  <DialogHeader>
                    <DialogTitle>{t("aiSubscriptions.disconnect")}</DialogTitle>
                    <DialogDescription>{t("aiSubscriptions.confirm")}</DialogDescription>
                  </DialogHeader>
                  <DialogFooter>
                    <DialogClose render={<Button variant="outline" />}>{t("aiSubscriptions.cancel")}</DialogClose>
                    <DialogClose render={<Button variant="destructive" onClick={() => action.mutate("disconnect")} />}>
                      {t("aiSubscriptions.disconnect")}
                    </DialogClose>
                  </DialogFooter>
                </DialogContent>
              </Dialog>
            )}
          </div>
        )
      )}
    </>
  );
}
function GatewayCard({ token, overview }: Pick<Props, "token"> & Pick<State, "overview">) {
  const { t } = useTranslation();
  const data = overview.data;
  const [draft, setDraft] = useState<Partial<Settings>>({});
  const save = useMutation({
    mutationFn: (settings: Settings) => api(token, "settings", settings),
    onSuccess: async () => {
      await overview.refetch();
      setDraft({});
      toast.success(t("aiSubscriptions.saved"));
    },
    onError: (e) => toast.error(e.message),
  });
  const target = draft.target ?? data?.key.target;
  function submit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!data || !target) return;
    const { rpm_limit, tpm_limit, max_parallel_requests } = { ...data.key, ...draft };
    const settings = { target, rpm_limit, tpm_limit, max_parallel_requests };
    save.mutate(settings);
  }
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("aiSubscriptions.limits")}</CardTitle>
        <CardDescription>{t("aiSubscriptions.alias")}</CardDescription>
      </CardHeader>
      <CardContent>
        {overview.isLoading && t("aiSubscriptions.loading")}
        {data && target && (
          <form className="flex flex-col gap-4 text-sm" onSubmit={submit}>
            {data.key.blocked && <p role="alert">{t("aiSubscriptions.blocked")}</p>}
            <div className="flex flex-col gap-2">
              <label htmlFor="target">{t("aiSubscriptions.target")}</label>
              <Select
                value={target}
                disabled={save.isPending}
                onValueChange={(value) => {
                  if (value) setDraft({ ...draft, target: value });
                }}
              >
                <SelectTrigger id="target" className="w-full">
                  <SelectValue>
                    {target} · {data.models[target]}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {Object.entries(data.models).map(([name, model]) => (
                    <SelectItem key={name} value={name}>
                      {name} · {model}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-3 sm:grid-cols-3">
              {(Object.keys(limits) as (keyof typeof limits)[]).map((k) => (
                <label key={k} className="flex flex-col justify-between gap-2">
                  {t(`aiSubscriptions.${k}`)}
                  <Input
                    type="number"
                    min={1}
                    max={limits[k]}
                    required
                    disabled={save.isPending}
                    value={draft[k] ?? data.key[k] ?? ""}
                    onChange={(e) => setDraft({ ...draft, [k]: e.target.value === "" ? "" : Number(e.target.value) })}
                  />
                </label>
              ))}
            </div>
            <div className="flex items-center justify-between">
              <a href={uiHref("models-and-endpoints")} className="text-primary underline">
                {t("aiSubscriptions.models")}
              </a>
              <Button type="submit" disabled={!data.models[target] || !Object.keys(draft).length || save.isPending}>
                {t("aiSubscriptions.save")}
              </Button>
            </div>
          </form>
        )}
      </CardContent>
    </Card>
  );
}
function UsageCard({
  days,
  usagePage,
  setFilters,
  overview,
  refresh,
}: Pick<State, "days" | "usagePage" | "setFilters" | "overview" | "refresh">) {
  const { t } = useTranslation();
  const data = overview.data;
  const pages = Math.max(1, Math.ceil((data?.usage.requests ?? 0) / 10));
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("aiSubscriptions.history")}</CardTitle>
        <CardAction className="flex gap-2">
          <Select
            value={days}
            onValueChange={(value) => {
              if (value) void setFilters({ days: value, usagePage: null });
            }}
          >
            <SelectTrigger aria-label={t("aiSubscriptions.period")}>
              <SelectValue>
                {days === "1" ? t("aiSubscriptions.today") : t("aiSubscriptions.days", { days })}
              </SelectValue>
            </SelectTrigger>
            <SelectContent>
              {periods.map((d) => (
                <SelectItem key={d} value={d}>
                  {d === "1" ? t("aiSubscriptions.today") : t("aiSubscriptions.days", { days: d })}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button
            size="icon"
            variant="outline"
            aria-label={t("aiSubscriptions.retry")}
            disabled={overview.isFetching}
            onClick={refresh}
          >
            <RefreshCw />
          </Button>
        </CardAction>
      </CardHeader>
      {data && (
        <CardContent className="space-y-4">
          <div className="flex flex-wrap gap-6">
            {metrics.map((k) => (
              <div key={k} className="text-sm text-muted-foreground">
                {t(`aiSubscriptions.${k}`)}{" "}
                <strong className="text-foreground">{data.usage[k].toLocaleString()}</strong>
              </div>
            ))}
          </div>
          <Table>
            <TableHeader>
              <TableRow>
                {columns.map((k) => (
                  <TableHead key={k}>{t(`aiSubscriptions.${k}`)}</TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.rows.map((r, i) => (
                <TableRow key={i}>
                  <TableCell>{time(r.started)}</TableCell>
                  <TableCell>{r.model_group || r.model}</TableCell>
                  <TableCell>
                    <Badge variant="secondary">{r.status}</Badge>
                  </TableCell>
                  {[r.prompt_tokens, r.completion_tokens, r.total_tokens, r.request_duration_ms].map((n, j) => (
                    <TableCell key={j}>{n?.toLocaleString() ?? "—"}</TableCell>
                  ))}
                </TableRow>
              ))}
              {!data.rows.length && (
                <TableRow>
                  <TableCell colSpan={7} className="h-20 text-center text-muted-foreground">
                    {t("aiSubscriptions.empty")}
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
          <div className="flex items-center justify-end gap-3 text-sm">
            <Button
              variant="outline"
              size="sm"
              disabled={usagePage === 1}
              onClick={() => setFilters({ usagePage: Math.min(pages, usagePage - 1) })}
            >
              {t("aiSubscriptions.previous")}
            </Button>
            {t("aiSubscriptions.page", { page: usagePage, total: pages })}
            <Button
              variant="outline"
              size="sm"
              disabled={usagePage >= pages}
              onClick={() => setFilters({ usagePage: usagePage + 1 })}
            >
              {t("aiSubscriptions.next")}
            </Button>
          </div>
        </CardContent>
      )}
    </Card>
  );
}
