import { NextResponse } from 'next/server';
import { cloudStatus } from '@/lib/cloud-status';
export const dynamic = 'force-dynamic';
export function GET() {
  const result = cloudStatus(process.env);
  return NextResponse.json(result.body, {
    status: result.status, headers: { 'Cache-Control': 'no-store' }
  });
}
