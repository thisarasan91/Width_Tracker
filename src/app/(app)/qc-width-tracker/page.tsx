import Link from "next/link";
import { DateRangePicker } from "@/components/DateRangePicker";
import { formatDateTime, formatNumber, getDisplayTimeZone } from "@/lib/format";
import { firstParam } from "@/lib/measurementFilters";
import { listQcArticles } from "@/lib/qcArticles";
import { createClient } from "@/lib/supabase/server";
import { ArticleForm } from "./ArticleForm";

const PAGE_PATH = "/qc-width-tracker";
const PAGE_SIZE = 50;

type SearchParams = Record<string, string | string[] | undefined>;

type QcMeasurement = {
  id: string;
  reading_number: number;
  width_mm: number | string;
  measured_at: string;
  source: "automatic" | "manual";
  batch: {
    batch_number: string;
    article: { article_number: string } | null;
    device: { device_name: string } | null;
  };
};

function isCalendarDate(value: string) {
  if (!/^(?!0000)\d{4}-\d{2}-\d{2}$/.test(value)) {
    return false;
  }
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

function parseFilters(params: SearchParams) {
  const rawArticle = firstParam(params.article_id).trim().toLowerCase();
  const rawFrom = firstParam(params.from).trim();
  const rawTo = firstParam(params.to).trim();
  const articleId = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(rawArticle) ? rawArticle : "";
  const from = isCalendarDate(rawFrom) ? rawFrom : "";
  const to = isCalendarDate(rawTo) ? rawTo : "";

  let error = "";
  if (rawArticle && !articleId) {
    error = "Select a saved article number.";
  } else if ((rawFrom && !from) || (rawTo && !to)) {
    error = "Select valid dates.";
  } else if (from && to && from > to) {
    error = "The start date must be on or before the end date.";
  }

  return { articleId, from, to, error };
}

function pageHref(page: number, filters: ReturnType<typeof parseFilters>) {
  const params = new URLSearchParams();
  if (filters.articleId) params.set("article_id", filters.articleId);
  if (filters.from) params.set("from", filters.from);
  if (filters.to) params.set("to", filters.to);
  if (page > 1) params.set("page", String(page));

  const query = params.toString();
  return query ? `${PAGE_PATH}?${query}` : PAGE_PATH;
}

export default async function QcWidthTrackerPage({ searchParams }: { searchParams: Promise<SearchParams> }) {
  const params = await searchParams;
  const filters = parseFilters(params);
  const requestedPage = Number(firstParam(params.page));
  const page =
    Number.isInteger(requestedPage) && requestedPage > 0 && Number.isSafeInteger(requestedPage * PAGE_SIZE)
      ? requestedPage
      : 1;
  const offset = (page - 1) * PAGE_SIZE;
  const timeZone = getDisplayTimeZone();
  const supabase = await createClient();

  let measurementsQuery = supabase
    .from("qc_measurements")
    .select(
      "id, reading_number, width_mm, measured_at, source, batch:qc_batches!inner(batch_number, article:qc_articles(article_number), device:devices(device_name))"
    )
    .order("measured_at", { ascending: false })
    .order("id", { ascending: false })
    .range(offset, offset + PAGE_SIZE);

  if (filters.articleId) {
    measurementsQuery = measurementsQuery.eq("batch.article_id", filters.articleId);
  }
  if (filters.from) {
    measurementsQuery = measurementsQuery.gte("measured_at", `${filters.from} 00:00:00 ${timeZone}`);
  }
  if (filters.to) {
    measurementsQuery = measurementsQuery.lte("measured_at", `${filters.to} 23:59:59.999999 ${timeZone}`);
  }

  const [articlesResult, measurementsResult] = await Promise.all([
    listQcArticles(supabase),
    filters.error ? null : measurementsQuery.returns<QcMeasurement[]>()
  ]);
  const articles = articlesResult.data ?? [];
  const readings = measurementsResult?.data?.slice(0, PAGE_SIZE) ?? [];
  const hasNext = (measurementsResult?.data?.length ?? 0) > PAGE_SIZE;
  const measurementError = filters.error || (measurementsResult?.error ? "Could not load saved measurements." : "");
  const matchingArticle = articles.some((article) => article.id === filters.articleId);

  return (
    <div className="page-stack">
      <header className="page-header">
        <h1>QC Width Tracker</h1>
      </header>

      <section className="panel" aria-labelledby="qc-readings-heading">
        <div className="section-heading">
          <h2 id="qc-readings-heading">Saved measurements</h2>
        </div>
        <form className="form-grid two-column" method="get" action={PAGE_PATH} key={pageHref(1, filters)}>
          <label>
            Article number
            <select name="article_id" defaultValue={filters.articleId} disabled={Boolean(articlesResult.error)}>
              <option value="">All articles</option>
              {filters.articleId && !matchingArticle ? (
                <option value={filters.articleId}>Unavailable article</option>
              ) : null}
              {articles.map((article) => (
                <option key={article.id} value={article.id}>
                  {article.article_number}
                </option>
              ))}
            </select>
          </label>
          <DateRangePicker from={filters.from} to={filters.to} idPrefix="qc-measurements-date-range" />
          <div className="form-actions">
            <button className="button primary" type="submit">
              Apply filters
            </button>
            <Link className="button secondary" href={PAGE_PATH}>
              Clear filters
            </Link>
          </div>
        </form>

        {measurementError ? (
          <p className="form-message" role="alert">
            {measurementError}
          </p>
        ) : readings.length ? (
          <div className="table-wrap">
            <table aria-labelledby="qc-readings-heading">
              <thead>
                <tr>
                  <th scope="col">Measured at</th>
                  <th scope="col">Article number</th>
                  <th scope="col">Batch number</th>
                  <th scope="col">Reading</th>
                  <th scope="col">Width (mm)</th>
                  <th scope="col">Method</th>
                  <th scope="col">Station</th>
                </tr>
              </thead>
              <tbody>
                {readings.map((reading) => (
                  <tr key={reading.id}>
                    <td>{formatDateTime(reading.measured_at)}</td>
                    <td>{reading.batch.article?.article_number ?? "Unavailable"}</td>
                    <td>{reading.batch.batch_number}</td>
                    <td>{reading.reading_number}</td>
                    <td>{formatNumber(reading.width_mm)}</td>
                    <td>{reading.source === "manual" ? "Manual" : "Automatic"}</td>
                    <td>{reading.batch.device?.device_name ?? "Unavailable"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="empty-state">No saved measurements match the current filters.</p>
        )}

        {!measurementError && (page > 1 || hasNext) ? (
          <nav className="form-actions" aria-label="Measurement pages">
            {page > 1 ? (
              <Link className="button secondary" href={pageHref(page - 1, filters)} rel="prev">
                Previous
              </Link>
            ) : null}
            {hasNext ? (
              <Link className="button secondary" href={pageHref(page + 1, filters)} rel="next">
                Next
              </Link>
            ) : null}
            <span className="muted">Page {page}</span>
          </nav>
        ) : null}
      </section>

      <section className="panel" aria-labelledby="qc-articles-heading">
        <div className="section-heading">
          <h2 id="qc-articles-heading">Elastic articles</h2>
        </div>
        <ArticleForm />
        {articlesResult.error ? (
          <p className="form-message" role="alert">
            Could not load saved article numbers.
          </p>
        ) : articles.length ? (
          <div className="table-wrap report-table-wrap">
            <table aria-labelledby="qc-articles-heading">
              <thead>
                <tr>
                  <th scope="col">Article number</th>
                  <th scope="col">Added</th>
                </tr>
              </thead>
              <tbody>
                {articles.map((article) => (
                  <tr key={article.id}>
                    <td>{article.article_number}</td>
                    <td>{formatDateTime(article.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="empty-state">Add an elastic article number to make it available on the QC station.</p>
        )}
      </section>
    </div>
  );
}
