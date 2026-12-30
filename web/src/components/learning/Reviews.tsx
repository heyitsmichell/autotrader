"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import Section from "../ui/Section";
import css from "../LearningView.module.css";

type Review = {
  id: number;
  created_at: string;
  status: string;
  n_outcomes: number | null;
  evidence: string | null;
  lessons: string | null;
  suggestions: string | null;
  error: string | null;
};
type Data = { reviews: Review[]; draft: { text: string; truncated: boolean } };

// All LLM text is rendered as plain React text, never as HTML.
export default function Reviews({ reload }: { reload: number }) {
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api<Data>("/api/learning/reviews")
      .then(d => { if (active) { setData(d); setError(null); } })
      .catch((e: unknown) => { if (active) setError(e instanceof Error ? e.message : "Unknown error"); });
    return () => { active = false; };
  }, [reload]);

  const reviews = data?.reviews ?? [];
  const draft = data?.draft;

  return (
    <>
      <Section title="Draft lessons" meta="Waiting for your approval. The bot does not use them." rule>
        {error && <p className="error">{error}</p>}
        {!data && !error && <p className="loading">Loading…</p>}
        {draft && (draft.text
          ? <pre className={css["evidence-summary"]}>{draft.text}{draft.truncated ? "\n… (cut off, too long to show)" : ""}</pre>
          : <p>No draft yet. One appears after a successful review.</p>)}
      </Section>

      <Section title="Past reviews" rule>
        {data && reviews.length === 0 && <p>No reviews yet.</p>}
        {reviews.map(r => (
          <details key={r.id}>
            <summary>
              {new Date(r.created_at).toLocaleDateString()} · {r.status === "ok"
                ? `${r.n_outcomes ?? 0} results reviewed, ${r.evidence || "unknown"} evidence`
                : "Review failed"}
            </summary>
            <pre className={css["evidence-summary"]}>
              {r.status === "ok"
                ? [r.lessons, r.suggestions].filter(Boolean).join("\n\n") || "No text."
                : r.error || "No details."}
            </pre>
          </details>
        ))}
      </Section>
    </>
  );
}
