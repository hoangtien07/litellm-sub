"use client";

import useAuthorized from "@/app/(dashboard)/hooks/useAuthorized";
import { apiClient } from "@/components/networking";
import { PageContent } from "@/components/shared/Page";
import { PageHeader, PageHeaderDescription, PageHeaderTitle } from "@/components/shared/PageHeader";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import type { components, paths } from "@/lib/http/schema";
import { isProxyAdminRole } from "@/utils/roles";
import { uiHref } from "@/utils/uiHref";
import { type UseQueryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Wallet } from "lucide-react";
import { useTranslation } from "react-i18next";

const endpoint = "/chatgpt/subscription";
type SubscriptionStatus = components["schemas"]["SubscriptionStatus"];
type SubscriptionUsage = components["schemas"]["SubscriptionUsage"];
type SubscriptionAction = paths[typeof endpoint]["post"]["requestBody"]["content"]["application/json"];
const time = (seconds: number) => new Date(seconds * 1000).toLocaleString();

export default function SubscriptionsPage() {
  const { accessToken, userRole, isViewOnly, isLoading, userId } = useAuthorized();
  const { t } = useTranslation();
  if (isLoading) return <p>{t("aiSubscriptions.loading")}</p>;
  if (!accessToken || !isProxyAdminRole(userRole) || isViewOnly)
    return <p role="alert">{t("aiSubscriptions.denied")}</p>;
  return <Subscription accessToken={accessToken} userId={userId} />;
}

type SubscriptionProps = { accessToken: string; userId: string | null };

function useSubscription({ accessToken, userId }: SubscriptionProps) {
  const queryClient = useQueryClient();
  const accountKey = ["chatgpt-subscription", userId, "status"];
  const usageKey = ["chatgpt-subscription", userId, "usage"];
  const accountOptions: UseQueryOptions<SubscriptionStatus> = {
    queryKey: accountKey,
    queryFn: ({ signal }) => {
      const login = queryClient.getQueryData<SubscriptionStatus>(accountKey)?.login;
      return login
        ? apiClient.post<SubscriptionStatus>(endpoint, {
            accessToken,
            signal,
            body: { action: "poll", attempt_id: login.attempt_id } satisfies SubscriptionAction,
          })
        : apiClient.get<SubscriptionStatus>(endpoint, { accessToken, signal });
    },
    refetchInterval: (query) => (query.state.data?.login ? query.state.data.login.interval * 1000 : false),
    retry: false,
    gcTime: 0,
  };
  const account = useQuery(accountOptions);
  const login = account.data?.login;
  const connected = account.data?.connected === true;
  const canReadUsage = connected && !login;
  const usageOptions: UseQueryOptions<SubscriptionUsage> = {
    queryKey: usageKey,
    queryFn: ({ signal }) => apiClient.get<SubscriptionUsage>(`${endpoint}/usage`, { accessToken, signal }),
    enabled: canReadUsage,
    refetchOnWindowFocus: false,
    retry: false,
    gcTime: 0,
  };
  const usage = useQuery(usageOptions);
  const action = useMutation({
    mutationFn: (body: SubscriptionAction) => apiClient.post<SubscriptionStatus>(endpoint, { accessToken, body }),
    onMutate: () => queryClient.cancelQueries({ queryKey: accountKey }),
    onSuccess: (data) => {
      queryClient.setQueryData(accountKey, data);
      if (!data.connected) queryClient.removeQueries({ queryKey: usageKey });
    },
  });
  function refresh() {
    void account.refetch();
    if (canReadUsage) void usage.refetch();
  }
  return { account, action, connected, login, usage, canReadUsage, refresh };
}

function Subscription(props: SubscriptionProps) {
  const { t } = useTranslation();
  const { account, action, connected, login, usage, canReadUsage, refresh } = useSubscription(props);
  const error = action.error?.message ?? account.error?.message;

  return (
    <PageContent>
      <PageHeader>
        <PageHeaderTitle>
          <Wallet />
          {t("shell.nav.items.aiSubscriptions")}
        </PageHeaderTitle>
        <PageHeaderDescription>{t("shell.pageDescriptions.aiSubscriptions")}</PageHeaderDescription>
      </PageHeader>
      {error && (
        <p role="alert" className="text-destructive">
          {error}
        </p>
      )}
      <Card>
        <CardHeader>
          <CardTitle>{t("aiSubscriptions.account")}</CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col items-start gap-4 text-sm">
          {account.isLoading && <p>{t("aiSubscriptions.loading")}</p>}
          {account.data && (
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={connected ? "default" : "secondary"}>
                {t(connected ? "aiSubscriptions.connected" : "aiSubscriptions.offline")}
              </Badge>
              {account.data.email && <span>{account.data.email}</span>}
              {usage.data?.plan && <span>{usage.data.plan}</span>}
            </div>
          )}
          {login ? (
            <>
              <p>{t("aiSubscriptions.code", { time: time(login.expires_at) })}</p>
              <code className="rounded bg-muted px-3 py-2 text-lg">{login.code}</code>
              <div className="flex flex-wrap items-center gap-3">
                <a className="text-primary underline" href={login.verification_url} target="_blank" rel="noreferrer">
                  {t("aiSubscriptions.open")}
                </a>
                <Button
                  variant="outline"
                  disabled={action.isPending}
                  onClick={() => action.mutate({ action: "cancel", attempt_id: login.attempt_id })}
                >
                  {t("aiSubscriptions.cancel")}
                </Button>
              </div>
            </>
          ) : (
            account.data && (
              <div className="flex flex-wrap items-center gap-3">
                <Button disabled={action.isPending} onClick={() => action.mutate({ action: "connect" })}>
                  {t(connected ? "aiSubscriptions.change" : "aiSubscriptions.signIn")}
                </Button>
                {connected && (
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
                        <DialogClose
                          render={
                            <Button variant="destructive" onClick={() => action.mutate({ action: "disconnect" })} />
                          }
                        >
                          {t("aiSubscriptions.disconnect")}
                        </DialogClose>
                      </DialogFooter>
                    </DialogContent>
                  </Dialog>
                )}
              </div>
            )
          )}
          {canReadUsage && usage.error && (
            <p role="alert" className="text-destructive">
              {usage.error.message}
            </p>
          )}
          {canReadUsage &&
            usage.data?.windows.map((window) => (
              <label key={window.limit_window_seconds} className="block w-full">
                {t("aiSubscriptions.window", {
                  hours: window.limit_window_seconds / 3600,
                  percent: window.used_percent,
                  time: window.reset_at ? time(window.reset_at) : t("aiSubscriptions.unknown"),
                })}
                <progress className="block w-full accent-primary" value={window.used_percent} max={100} />
              </label>
            ))}
          <div className="flex flex-wrap items-center gap-3">
            <a href={uiHref("models-and-endpoints")} className="text-primary underline">
              {t("aiSubscriptions.models")}
            </a>
            <a href={uiHref("usage")} className="text-primary underline">
              {t("aiSubscriptions.viewSubscriptionCosts")}
            </a>
            <Button variant="outline" onClick={refresh}>
              {t("aiSubscriptions.retry")}
            </Button>
          </div>
        </CardContent>
      </Card>
    </PageContent>
  );
}
