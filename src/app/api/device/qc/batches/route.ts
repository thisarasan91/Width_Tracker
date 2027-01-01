import { NextResponse } from "next/server";
import { authenticateDeviceRequest } from "@/lib/deviceApi";

export const runtime = "nodejs";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const BATCH_NUMBER = /^[A-Za-z0-9]{1,100}$/;

type QcReading = {
  width_mm: number;
  measured_at_utc: string;
  source: "automatic" | "manual";
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value);
}

function normalizeReading(value: unknown): QcReading | null {
  if (!isRecord(value)) {
    return null;
  }

  const { width_mm, measured_at_utc, source } = value;
  if (
    typeof width_mm !== "number" || !Number.isFinite(width_mm) || width_mm <= 0 || width_mm >= 1e10 ||
    typeof measured_at_utc !== "string" ||
    !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(measured_at_utc) ||
    (source !== "automatic" && source !== "manual")
  ) {
    return null;
  }

  const measuredAt = new Date(measured_at_utc);
  const width = Math.round((width_mm + Number.EPSILON) * 100) / 100;
  if (
    !Number.isFinite(measuredAt.getTime()) || measuredAt.toISOString() !== measured_at_utc ||
    measuredAt.getUTCFullYear() === 0 || width <= 0 || width >= 1e10
  ) {
    return null;
  }

  return { width_mm: width, measured_at_utc, source };
}

function fail(message: string, status: number) {
  return NextResponse.json({ success: false, message }, { status });
}

export async function POST(request: Request) {
  const auth = await authenticateDeviceRequest(request);
  if (!auth.ok) {
    return fail(auth.message, auth.status);
  }

  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return fail("Invalid QC batch JSON.", 400);
  }

  if (!isRecord(body)) {
    return fail("Invalid QC batch.", 400);
  }

  const { client_batch_id, article_id, batch_number, measurements } = body;
  if (
    !isUuid(client_batch_id) || !isUuid(article_id) ||
    typeof batch_number !== "string" || !BATCH_NUMBER.test(batch_number) ||
    !Array.isArray(measurements) || measurements.length === 0
  ) {
    return fail("A batch ID, article ID, alphanumeric batch number and at least one QC reading are required.", 422);
  }

  const readings: QcReading[] = [];
  for (const measurement of measurements) {
    const reading = normalizeReading(measurement);
    if (!reading) {
      return fail(`Invalid QC reading at position ${readings.length + 1}.`, 422);
    }
    readings.push(reading);
  }

  const { data: receipt, error } = await auth.admin.rpc("store_qc_batch", {
    p_device_id: auth.device.id,
    p_client_batch_id: client_batch_id,
    p_article_id: article_id,
    p_batch_number: batch_number,
    p_measurements: readings
  }).single<{ batch_id: string; rows_stored: number; replayed: boolean }>();

  if (error) {
    if (error.code === "23505") {
      return fail("This QC batch ID already belongs to different measurements.", 409);
    }
    if (error.code === "23503") {
      return fail("The QC article or device could not be found.", 404);
    }
    console.error("QC batch storage failed", error.code, error.message);
    return fail("Could not store the QC batch. Retry required.", 500);
  }

  return NextResponse.json({ success: true, client_batch_id, ...receipt });
}
