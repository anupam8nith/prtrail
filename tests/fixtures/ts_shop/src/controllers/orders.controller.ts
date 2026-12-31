import type { Request, Response } from "express";
import { orderService } from "@/services";

export async function createOrder(req: Request, res: Response) {
  const order = await orderService.create(req.body);
  res.status(201).json(order);
}

export const getOrder = async (req: Request, res: Response) => {
  const order = await orderService.get(req.params.id);
  res.json(order);
};
