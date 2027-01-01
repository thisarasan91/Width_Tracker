"use client";

import { useActionState } from "react";
import { Plus } from "lucide-react";
import { SubmitButton } from "@/components/SubmitButton";
import { QC_ARTICLE_NUMBER_MAX_LENGTH } from "@/lib/qcArticles";
import { addQcArticleAction } from "./actions";

export function ArticleForm() {
  const [state, formAction] = useActionState(addQcArticleAction, { ok: false, message: "" });

  return (
    <form className="form-grid two-column" action={formAction}>
      <label>
        Elastic article number
        <input name="article_number" maxLength={QC_ARTICLE_NUMBER_MAX_LENGTH} required spellCheck={false} />
      </label>
      <div className="form-actions">
        <SubmitButton>
          <Plus aria-hidden="true" className="icon" />
          Add article
        </SubmitButton>
      </div>
      {state.message ? (
        <p className={state.ok ? "form-message success full-width" : "form-message full-width"} role="status">
          {state.message}
        </p>
      ) : null}
    </form>
  );
}
