"use server";

import { revalidatePath } from "next/cache";
import { requireUser } from "@/lib/auth";
import { QC_ARTICLE_NUMBER_MAX_LENGTH } from "@/lib/qcArticles";
import { createClient } from "@/lib/supabase/server";
import type { ActionState } from "@/lib/types";

export async function addQcArticleAction(_state: ActionState, formData: FormData): Promise<ActionState> {
  const user = await requireUser();
  const value = formData.get("article_number");
  const articleNumber = typeof value === "string" ? value.trim() : "";

  if (!articleNumber || Array.from(articleNumber).length > QC_ARTICLE_NUMBER_MAX_LENGTH) {
    return {
      ok: false,
      message: `Enter an elastic article number of 1 to ${QC_ARTICLE_NUMBER_MAX_LENGTH} characters.`
    };
  }

  const supabase = await createClient();
  const { error } = await supabase.from("qc_articles").insert({
    article_number: articleNumber,
    created_by: user.id
  });
  if (error) {
    return {
      ok: false,
      message: error.code === "23505" ? "This article number is already saved." : "Could not save the article number."
    };
  }

  revalidatePath("/qc-width-tracker");
  return { ok: true, message: "Article number saved." };
}
