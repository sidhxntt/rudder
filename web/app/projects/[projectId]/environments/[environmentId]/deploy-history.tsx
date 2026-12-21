"use client";

import { deploymentReasonTitle, deploymentStatusLabel, isRestorable, shortAgo } from "@/lib/status";
import type { Deployment, DeploymentStatus } from "@/lib/types";
import { Button } from "@/components/ui/button";

const STATUS_COLOR: Record<DeploymentStatus, string> = {
  queued: "text-status-building",
  building: "text-status-building",
  deploying: "text-status-building",
  live: "text-status-live",
  failed: "text-status-failed",
  superseded: "text-status-draining",
};

export function DeployHistory({
  deployments,
  deploymentUrls = {},
  selectedId,
  onSelect,
  onRedeploy,
  redeployPending = false,
  onRollback,
  rollbackPending = false,
}: {
  deployments: readonly Deployment[];
  deploymentUrls?: Readonly<Record<string, string>>;
  selectedId: string | null;
  onSelect: (deploymentId: string) => void;
  onRedeploy?: () => void;
  redeployPending?: boolean;
  onRollback?: (deploymentId: string) => void;
  rollbackPending?: boolean;
}) {
  const redeployControl = onRedeploy ? (
    <div className="flex items-center justify-end border-b border-hairline px-lg py-sm">
      <Button onClick={onRedeploy} disabled={redeployPending} variant="outline" size="sm">
        {redeployPending ? "Redeploying…" : "Redeploy"}
      </Button>
    </div>
  ) : null;

  if (deployments.length === 0) {
    return (
      <div>
        {redeployControl}
        <p className="px-lg py-md text-micro text-ink-faint">no deployments yet</p>
      </div>
    );
  }

  return (
    <div className="rd-scroll min-h-0 flex-1 overflow-auto">
      {redeployControl}
      <table className="w-full border-collapse">
        <tbody>
          {deployments.map((deployment) => {
            const pruned = Boolean(deployment.pruned_at);
            const canRollback = isRestorable(deployment);
            const permanentUrl = deploymentUrls[deployment.id];
            return (
            <tr
              key={deployment.id}
              onClick={() => onSelect(deployment.id)}
              className={[
                "cursor-pointer border-b border-hairline-faint",
                deployment.id === selectedId ? "bg-surface-raised" : "hover:bg-surface-raised",
              ].join(" ")}
            >
              <td className="px-lg py-sm">
                {/* Nullable: a deploy that dies before the clone resolves
                    never gets a SHA. That is exactly the row worth reading. */}
                <span className="font-mono text-micro text-ink">
                  {deployment.commit_sha ? deployment.commit_sha.slice(0, 7) : "—"}
                </span>
                {deployment.reason ? (
                  <span
                    className="ml-sm text-micro text-ink-mute"
                    title={deploymentReasonTitle(deployment.reason)}
                  >
                    {deployment.reason}
                  </span>
                ) : null}
              </td>
              <td className="py-sm">
                <span className={`text-micro ${STATUS_COLOR[deployment.status]}`}>
                  {deploymentStatusLabel(deployment)}
                </span>
                {pruned ? (
                  <span
                    className="ml-sm text-micro text-ink-faint"
                    title="Removed by release retention; redeploy its commit to run it again"
                  >
                    pruned
                  </span>
                ) : null}
              </td>
              <td className="py-sm">
                <span className="text-micro text-ink-mute">{shortAgo(deployment.created_at)}</span>
              </td>
              <td className="px-lg py-sm text-right">
                <div className="flex items-center justify-end gap-sm">
                  <span className="text-micro text-ink-faint">
                    {/* When it went live, not that it is live: a superseded
                        row keeps its timestamp. The status column says which
                        release is serving. */}
                    {deployment.became_live_at ? `went live ${shortAgo(deployment.became_live_at)}` : "—"}
                  </span>
                  {permanentUrl ? (
                    <a
                      href={permanentUrl}
                      target="_blank"
                      rel="noreferrer"
                      onClick={(event) => event.stopPropagation()}
                      className="max-w-28 truncate font-mono text-micro text-ink-secondary underline decoration-hairline-strong underline-offset-2 hover:text-ink"
                    >
                      {permanentUrl.replace(/^https?:\/\//, "")}
                    </a>
                  ) : null}
                  {canRollback && onRollback ? (
                    <Button
                      onClick={(event) => {
                        event.stopPropagation();
                        onRollback(deployment.id);
                      }}
                      disabled={rollbackPending}
                      variant="outline"
                      size="sm"
                    >
                      Restore
                    </Button>
                  ) : null}
                </div>
              </td>
            </tr>
            );
          })}
        </tbody>
      </table>
      <p className="px-lg py-md text-micro text-ink-faint">
        Every deployment is an immutable artifact — image tags are never reused. On
        Kubernetes, earlier releases are stopped and kept as restore targets; the
        oldest are pruned.
      </p>
    </div>
  );
}
