import type { SlangHit } from "@wscf/shared";
import { Fragment } from "react";

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

interface Props {
  text: string;
  slang: SlangHit[];
}

/** 正文中命中黑话的词加玫红下划线（长词优先匹配）。 */
export function SlangText({ text, slang }: Props) {
  const terms = Array.from(new Set(slang.map((item) => item.term).filter(Boolean))).sort(
    (a, b) => b.length - a.length,
  );
  if (!text) return <>{text}</>;
  if (terms.length === 0) return <>{text}</>;

  const pattern = new RegExp("(" + terms.map(escapeRegExp).join("|") + ")", "g");
  const parts = text.split(pattern);

  return (
    <>
      {parts.map((part, index) =>
        index % 2 === 1 ? (
          <span key={index} className="slang-hit">
            {part}
          </span>
        ) : part ? (
          <Fragment key={index}>{part}</Fragment>
        ) : null,
      )}
    </>
  );
}
