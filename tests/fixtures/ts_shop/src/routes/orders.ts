import { Router } from "express";
import { createOrder, getOrder } from "../controllers/orders.controller";
import { validate } from "../middleware/validate";
import { CreateOrderSchema } from "@/schemas/order";

const router = Router();

router.post("/orders", validate(CreateOrderSchema), createOrder);
router.get("/orders/:id", getOrder);

export default router;
