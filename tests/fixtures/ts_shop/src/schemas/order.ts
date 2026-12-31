import { z } from "zod";

export const CreateOrderSchema = z.object({
  email: z.string().email(),
  items: z.array(z.string()).min(1),
  note: z.string().optional(),
});
