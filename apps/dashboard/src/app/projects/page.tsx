"use client";

import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { useLive } from "@/lib/live";
import { useApi } from "@/lib/use-api";

interface Idea {
  id: number;
  name: string;
  title: string;
  template: string;
  score: number;
  score_reasons: string[];
  status: string;
  repository: string | null;
  roadmap: string[];
}

export default function Projects() {
  const { state } = useLive();
  const ideas = useApi<Idea[]>("/api/ideas", state?.ideas.map((i) => `${i.id}${i.status}`).join());
  return (
    <div className="grid">
      <Panel id="ideas" title="Project ideas (scored)" className="span-3">
        <div className="scroll tall">
          {ideas.status === "loading" ? <Skeleton rows={8} /> :
            ideas.status === "error" ? <Empty>{`Could not load ideas: ${ideas.error}`}</Empty> :
            ideas.data.length === 0 ? (
              <Empty>No ideas yet. The weekly cycle generates them, or run `nexus ideas generate`.</Empty>
            ) : (
              <ul className="cards">
                {ideas.data.map((idea) => (
                  <li key={idea.id} className="card">
                    <div className="card-head">
                      <strong>{idea.title}</strong>
                      <span className="score num">{idea.score.toFixed(2)}</span>
                    </div>
                    <div className="card-meta">
                      <StatusPill value={idea.status} />
                      <span className="tag">{idea.template}</span>
                      <code>{idea.repository ?? idea.name}</code>
                    </div>
                    <p className="muted">{idea.score_reasons.join(" · ")}</p>
                    {idea.roadmap.length ? (
                      <ol className="roadmap">{idea.roadmap.slice(0, 4).map((m) => <li key={m}>{m}</li>)}</ol>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
    </div>
  );
}
