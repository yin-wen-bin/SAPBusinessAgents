import { useState, type ReactNode } from "react";

const pageSize = 30_000;
const numbered = /^\s*(\d{1,9})[.)]\s+/;
const cells = (line:string) => line.trim().replace(/^\||\|$/g, "").split("|").map(s=>s.trim());

/** Small, deliberately non-HTML Markdown subset for untrusted assistant text. */
export default function SafeMarkdown({ text, locale }: { text: string; locale?: "zh"|"en" }) {
  const [limit,setLimit]=useState(pageSize);
  const inline = (value: string): ReactNode[] => {
    const result: ReactNode[] = [];
    const source = value.replace(/!\[([^\[\]]*)\]\([^)]*\)/g, "[$1]");
    const pattern = /\[([^\[\]]+)\]\(([^)]+)\)|`([^`]+)`|\*\*([^*]+)\*\*/g;
    let cursor = 0;
    for (const match of source.matchAll(pattern)) {
      const position = match.index ?? 0;
      if (position > cursor) result.push(source.slice(cursor, position));
      if (match[1] !== undefined) {
        const href = match[2].trim();
        result.push((/^https?:\/\//i.test(href) || /^\/(?![\\/])/.test(href)) && !/[\u0000-\u001f]/.test(href)
          ? <a key={position} href={href} rel="noopener noreferrer" target="_blank">{match[1]}</a>
          : <span key={position}>{match[1]}</span>);
      } else if (match[3] !== undefined) result.push(<code key={position}>{match[3]}</code>);
      else result.push(<strong key={position}>{match[4]}</strong>);
      cursor = position + match[0].length;
    }
    if (cursor < source.length) result.push(source.slice(cursor));
    return result;
  };
  const lines = text.slice(0, limit).split(/\r?\n/);
  const tableAt=(i:number)=>{
    if(!locale || !lines[i]?.includes("|") || !lines[i+1]?.includes("|"))return false;
    const separator=cells(lines[i+1]);
    return separator.length>1 && separator.every(c=>/^:?-{3,}:?$/.test(c)) && separator.length===cells(lines[i]).length;
  };
  const blocks: ReactNode[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index += 1; continue; }
    if (line.startsWith("```")) {
      const code: string[] = [];
      index += 1;
      while (index < lines.length && !lines[index].startsWith("```")) code.push(lines[index++]);
      if (index < lines.length) index += 1;
      blocks.push(<pre key={blocks.length}><code>{code.join("\n")}</code></pre>);
      continue;
    }
    const heading = /^(#{1,3})\s+(.+)$/.exec(line);
    if (heading) {
      blocks.push(<h4 key={blocks.length}>{inline(heading[2])}</h4>);
      index += 1;
      continue;
    }
    if (tableAt(index)) {
      const columns=cells(line);
      index+=2;
      const rows:ReactNode[]=[];
      while(index<lines.length && lines[index].includes("|")){
        const row=cells(lines[index]);
        if(row.length!==columns.length)break;
        rows.push(<tr key={index++}>{row.map((c,i)=><td key={i}>{inline(c)}</td>)}</tr>);
      }
      blocks.push(<div key={blocks.length} className="work-table" role="region" tabIndex={0} aria-label={locale==="zh"?"回答表格":"Response table"}>
        <table><thead><tr>{columns.map((c,i)=><th key={i} scope="col">{inline(c)}</th>)}</tr></thead>
        <tbody>{rows}</tbody></table></div>);
      continue;
    }
    if (locale && numbered.test(line)) {
      const items:ReactNode[]=[];
      while(index<lines.length && numbered.test(lines[index])){
        items.push(<li key={index} value={Number(numbered.exec(lines[index])![1])}>{inline(lines[index++].replace(numbered,""))}</li>);
      }
      blocks.push(<ol key={blocks.length}>{items}</ol>);
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items: ReactNode[] = [];
      while (index < lines.length && /^\s*[-*]\s+/.test(lines[index])) {
        items.push(<li key={items.length}>{inline(lines[index++].replace(/^\s*[-*]\s+/, ""))}</li>);
      }
      blocks.push(<ul key={blocks.length}>{items}</ul>);
      continue;
    }
    const paragraph: string[] = [];
    while (index < lines.length && lines[index].trim() && !lines[index].startsWith("```")
      && !/^\s*[-*]\s+/.test(lines[index]) && !/^#{1,3}\s+/.test(lines[index])
      && !(locale && numbered.test(lines[index])) && !tableAt(index)) {
      paragraph.push(lines[index++]);
    }
    blocks.push(<p key={blocks.length}>{inline(paragraph.join(" "))}</p>);
  }
  return <div className="draft-safe-markdown">{blocks}
    {locale && limit<text.length && <button type="button" onClick={()=>setLimit(n=>n+pageSize)}>
      {locale==="zh"?"继续阅读剩余内容":"Read more"}</button>}
  </div>;
}
