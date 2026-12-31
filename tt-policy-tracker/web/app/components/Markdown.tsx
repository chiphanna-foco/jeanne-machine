import { Fragment, type ReactNode } from "react";

// Small Markdown renderer for draft bodies: headings, paragraphs, flat lists,
// tables, quotes, rules, bold, italic, code and links. It builds React elements
// (never raw HTML), and only http(s) and mailto links become links. Anything it
// doesn't know stays visible as plain text.

const INLINE =
  /\\([\\`*_[\](){}#+\-.!|>~])|\[([^\]]+)\]\(((?:https?:\/\/|mailto:)(?:[^\s()]|\([^\s()]*\))+)\)|\*\*(.+?)\*\*(?!\*)|`([^`]+)`|\*([^*\s](?:[^*]*[^*\s])?)\*|(?<![A-Za-z0-9])_([^_\s](?:[^_]*[^_\s])?)_(?![A-Za-z0-9])/;

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let rest = text;
  let key = 0;
  for (let m = INLINE.exec(rest); m; m = INLINE.exec(rest)) {
    if (m.index) out.push(rest.slice(0, m.index));
    const [all, escaped, label, href, bold, code, star, under] = m;
    key += 1;
    if (escaped) out.push(escaped);
    else if (href)
      out.push(
        <a key={key} href={href} target="_blank" rel="noreferrer">
          {inline(label)}
        </a>,
      );
    else if (bold) out.push(<strong key={key}>{inline(bold)}</strong>);
    else if (code) out.push(<code key={key}>{code}</code>);
    else out.push(<em key={key}>{inline(star ?? under)}</em>);
    rest = rest.slice(m.index + all.length);
  }
  if (rest) out.push(rest);
  return out;
}

const HEADING = /^(#{1,6})\s+(.+?)\s*#*$/;
const BULLET = /^\s*[-*+]\s+/;
const NUMBER = /^\s*(\d+)[.)]\s+/;
const QUOTE = /^\s*>\s?/;
const RULE = /^\s*([-*_])(?:\s*\1){2,}\s*$/;
const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

const cells = (line: string) =>
  line
    .trim()
    .replace(/^\||(?<!\\)\|$/g, "")
    .split(/(?<!\\)\|/)
    .map((c) => c.trim());

export function Markdown({ text }: { text: string }) {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;

  const isTable = (n: number) =>
    lines[n].includes("|") && !!lines[n + 1]?.includes("|") && TABLE_RULE.test(lines[n + 1]);
  const startsBlock = (n: number) =>
    [HEADING, BULLET, NUMBER, QUOTE, RULE].some((r) => r.test(lines[n])) || isTable(n);

  const list = (marker: RegExp) => {
    const items: string[] = [];
    while (i < lines.length) {
      if (marker.test(lines[i])) items.push(lines[i++].replace(marker, ""));
      // An indented line continues the item above it.
      else if (/^\s+\S/.test(lines[i]) && !startsBlock(i)) items[items.length - 1] += ` ${lines[i++].trim()}`;
      // A blank line between two items does not end the list.
      else if (!lines[i].trim() && i + 1 < lines.length && marker.test(lines[i + 1])) i++;
      else break;
    }
    return items.map((t, n) => <li key={n}>{inline(t)}</li>);
  };

  while (i < lines.length) {
    const line = lines[i];
    const key = i;
    const heading = HEADING.exec(line);
    if (!line.trim()) i++;
    else if (heading) {
      const Tag = `h${Math.min(heading[1].length, 4)}` as "h1" | "h2" | "h3" | "h4";
      blocks.push(<Tag key={key}>{inline(heading[2])}</Tag>);
      i++;
    } else if (RULE.test(line)) {
      blocks.push(<hr key={key} />);
      i++;
    } else if (isTable(i)) {
      const head = cells(line);
      const rows: string[][] = [];
      for (i += 2; i < lines.length && lines[i].includes("|"); i++) rows.push(cells(lines[i]));
      blocks.push(
        <table key={key}>
          <thead>
            <tr>{head.map((c, n) => <th key={n}>{inline(c)}</th>)}</tr>
          </thead>
          <tbody>
            {rows.map((r, n) => (
              <tr key={n}>{r.map((c, k) => <td key={k}>{inline(c)}</td>)}</tr>
            ))}
          </tbody>
        </table>,
      );
    } else if (BULLET.test(line)) blocks.push(<ul key={key}>{list(BULLET)}</ul>);
    else if (NUMBER.test(line)) {
      const start = Number(NUMBER.exec(line)![1]);
      blocks.push(<ol key={key} start={start}>{list(NUMBER)}</ol>);
    } else {
      const quote = QUOTE.test(line);
      const para = [line.replace(QUOTE, "")];
      for (i++; i < lines.length && lines[i].trim() && (quote ? QUOTE.test(lines[i]) : !startsBlock(i)); i++)
        para.push(lines[i].replace(QUOTE, ""));
      const body = para.map((l, n) => (
        <Fragment key={n}>
          {n > 0 && <br />}
          {inline(l)}
        </Fragment>
      ));
      blocks.push(quote ? <blockquote key={key}><p>{body}</p></blockquote> : <p key={key}>{body}</p>);
    }
  }
  return <>{blocks}</>;
}
