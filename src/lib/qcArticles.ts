import type { SupabaseClient } from "@supabase/supabase-js";

export const QC_ARTICLE_NUMBER_MAX_LENGTH = 100;

export type QcArticle = {
  id: string;
  article_number: string;
  created_at: string;
};

export async function listQcArticles(supabase: SupabaseClient) {
  const articles: QcArticle[] = [];
  let lastArticleNumber: string | undefined;

  while (true) {
    let query = supabase
      .from("qc_articles")
      .select("id, article_number, created_at")
      .order("article_number")
      .limit(500);
    if (lastArticleNumber !== undefined) {
      query = query.gt("article_number", lastArticleNumber);
    }

    const { data, error } = await query.returns<QcArticle[]>();
    if (error) {
      return { data: null, error };
    }
    if (data.length === 0) {
      return { data: articles, error: null };
    }

    articles.push(...data);
    lastArticleNumber = data[data.length - 1].article_number;
  }
}
