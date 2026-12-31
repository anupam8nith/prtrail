import { orderService } from "@/services";

interface UpdateOrderBody {
  note: string;
  priority?: number;
}

export async function GET(_req: Request, { params }: { params: { id: string } }) {
  return Response.json(await orderService.get(params.id));
}

export async function PATCH(req: Request, { params }: { params: { id: string } }) {
  const body = (await req.json()) as UpdateOrderBody;
  return Response.json({ id: params.id, ...body });
}
