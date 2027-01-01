import { ReportClient } from "@/components/ReportClient";
import { createClient } from "@/lib/supabase/server";
import { readMeasurementFilters } from "@/lib/measurementFilters";
import { listQcArticles } from "@/lib/qcArticles";
import { isQcReportDevice, REPORT_DEVICE_SELECT, type ReportDevice } from "@/lib/reportData";

type ReportsPageProps = {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

export default async function ReportsPage({ searchParams }: ReportsPageProps) {
  const filters = readMeasurementFilters(await searchParams);
  const supabase = await createClient();
  const [devicesResult, programsResult, articlesResult] = await Promise.all([
    supabase.from("devices").select(REPORT_DEVICE_SELECT).order("device_name")
      .limit(1, { referencedTable: "qc_batches" }).returns<ReportDevice[]>(),
    supabase.from("programs").select("id, program_name").order("program_name"),
    listQcArticles(supabase)
  ]);
  const devices = devicesResult.data ?? [];
  const articles = articlesResult.data ?? [];
  const device = devices.find((option) => option.id === filters.deviceId);
  if (isQcReportDevice(device) && filters.programId && articlesResult.data && !articles.some((article) => article.id === filters.programId)) {
    filters.programId = "";
  }

  return (
    <div className="page-stack">
      <header className="page-header">
        <div>
          <p className="eyebrow">Reports</p>
          <h1>Width vs Time</h1>
        </div>
      </header>

      <ReportClient
        devices={devices}
        programs={programsResult.data ?? []}
        articles={articles}
        initialFilters={filters}
      />
    </div>
  );
}
