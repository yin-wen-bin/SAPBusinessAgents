import type { Locale } from "../lib/types";

// Display convention only. Never interpret a sentence (including “passed”) as a platform verdict.
const headings = [
  ["结论", "Conclusion"], ["依据", "Evidence"],
  ["待确认", "To confirm"], ["下一步", "Next step"],
] as const;

function sectionsOf(text: string) {
  const sections: { index: number; lines: string[] }[] = [];
  for (const line of text.trim().split(/\r?\n/)) {
    const match = /^\s*(结论|依据|待确认|下一步|Conclusion|Evidence|To confirm|Next step)\s*[:：]\s*(.*)$/i.exec(line);
    if (match) {
      const index = headings.findIndex(pair => pair.some(h => h.toLowerCase() === match[1].toLowerCase()));
      if ((!sections.length && index !== 0) || sections.some(s => s.index === index)) return null;
      sections.push({ index, lines: [match[2]] });
    } else if (sections.length) sections[sections.length - 1].lines.push(line);
    else return null;
  }
  return sections.length && sections.every(s => s.lines.join("\n").trim()) ? sections : null;
}

function Paragraphs({ text }: { text: string }) {
  return <>{text.trim().split(/\n\s*\n/).map((p, i) => <p key={i} className="review-prose">{p}</p>)}</>;
}

export default function TrialReviewNarrative({ text, locale, question = false }: { text: string; locale: Locale; question?: boolean }) {
  if (typeof text !== "string" || !text.trim()) return null;
  const zh = locale === "zh", sections = sectionsOf(text);
  if (sections) return <dl className="review-narrative">
    {sections.map(({ index, lines }) => <div key={index}>
      <dt>{headings[index][zh ? 0 : 1]}</dt><dd><Paragraphs text={lines.join("\n")} /></dd>
    </div>)}
  </dl>;
  // Older reviews are free text. Do not guess what was verified, or clip a question the user must answer.
  const paragraphs = text.trim().split(/\n\s*\n/);
  if (question || text.length <= (zh ? 180 : 360)) return <div className="review-legacy"><Paragraphs text={text} /></div>;
  // Surface an explicitly requested action even in old prose. Never turn an observed row,
  // count or comparison into an inferred business conclusion. Keep the complete verbatim review.
  const next = paragraphs.slice(1).filter(p => /^(?:请(?:提供|补充|确认|核对)|需要(?:提供|补充|绑定)|Please (?:provide|confirm|check)\b)/i.test(p));
  return <div className="review-legacy">
    {paragraphs.length > 1 && paragraphs[0].length <= (zh ? 180 : 360) && <p className="review-prose">{paragraphs[0]}</p>}
    {!!next.length && <dl className="review-narrative"><div><dt>{headings[3][zh ? 0 : 1]}</dt>
      <dd>{next.map((p, i) => <p className="review-prose" key={i}>{p}</p>)}</dd></div></dl>}
    <details><summary>{zh ? "审阅原文" : "Original review"}</summary><Paragraphs text={text} /></details>
  </div>;
}
