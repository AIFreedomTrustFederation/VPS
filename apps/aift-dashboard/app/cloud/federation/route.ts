import { handleCloudFederation } from '@/lib/cloud-federation-route';
export const dynamic='force-dynamic';
export const runtime='nodejs';
export async function GET(request: Request){return handleCloudFederation(request);}
export async function POST(request: Request){return handleCloudFederation(request);}
