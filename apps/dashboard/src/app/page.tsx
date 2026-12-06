"use client";

import type { CSSProperties } from "react";
import { AnimatedNumber } from "@/components/AnimatedNumber";
import { JobList, RepairList, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { useLive } from "@/lib/live";

export default function Overview() {
  const { state } = useLive();
  const p = state?.portfolio;
  const merged = state?.repairs.filter((r) => r.status === "merged").length ?? null;
  const categories = Object.entries(p?.by_category ?? {});
  const maxCat = Math.max(1, ...categories.map(([, n]) => n));

  return (
    <div className="grid">
      <div className="kpis" role="list">
        {[
          { label: "Repositories", value: p?.repositories, decimals: 0 },
          { label: "Average health", value: p?.average_health, decimals: 1 },
          { label: "Jobs running", value: state ? state.queue.running ?? 0 : null, decimals: 0 },
          { label: "Fixes merged", value: merged, decimals: 0 },
        ].map((k) => (
          <div className="kpi" role="listitem" key={k.label}>
            <span className="kpi-label">{k.label}</span>
            <span className="kpi-value"><AnimatedNumber value={k.value} decimals={k.decimals} /></span>
          </div>
        ))}
      </div>
      <Panel id="activity" title="Activity" index={1} className="span-2">
        <div className="scroll">{state ? <JobList jobs={state.jobs} /> : <Skeleton />}</div>
      </Panel>
      <Panel id="repairs" title="Autonomous repairs" index={2}>
        <div className="scroll">{state ? <RepairList repairs={state.repairs} /> : <Skeleton />}</div>
      </Panel>
      <Panel id="categories" title="Portfolio by category" index={3}>
        <ul className="bars scroll">
          {categories.map(([name, n]) => (
            <li key={name} className="bar-row">
              <span className="bar-label">{name.replace(/_/g, " ")}</span>
              <span className="bar-track">
                <span className="bar-fill" style={{ "--v": n / maxCat } as CSSProperties} />
              </span>
              <span className="bar-value num">{n}</span>
            </li>
          ))}
        </ul>
      </Panel>
    </div>
  );
}
