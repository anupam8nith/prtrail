"use server";

import { orderService } from "@/services";

export async function placeOrder(email: string, items: string[]) {
  return orderService.create({ email, items });
}
