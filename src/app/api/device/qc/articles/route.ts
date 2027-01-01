import { NextResponse } from "next/server";
import { authenticateDeviceRequest } from "@/lib/deviceApi";
import { listQcArticles } from "@/lib/qcArticles";

export const runtime = "nodejs";

export async function GET(request: Request) {
  const auth = await authenticateDeviceRequest(request);
  if (!auth.ok) {
    return NextResponse.json({ success: false, message: auth.message }, { status: auth.status });
  }

  const { data: articles, error } = await listQcArticles(auth.admin);
  if (error) {
    return NextResponse.json({ success: false, message: "Could not load QC articles." }, { status: 500 });
  }

  return NextResponse.json({ success: true, articles }, { headers: { "Cache-Control": "private, no-store" } });
}
