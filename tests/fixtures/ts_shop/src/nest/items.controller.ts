import { Body, Controller, Get, Param, Post } from "@nestjs/common";
import { EventPattern } from "@nestjs/microservices";
import { CreateItemDto } from "./dto";
import { ItemsService } from "./items.service";

@Controller("items")
export class ItemsController {
  constructor(private readonly items: ItemsService) {}

  @Post()
  create(@Body() dto: CreateItemDto) {
    return this.items.create(dto);
  }

  @Get(":id")
  find(@Param("id") id: string) {
    return this.items.find(id);
  }

  @EventPattern("item.created")
  onCreated(data: { id: string }) {
    return this.items.find(data.id);
  }
}
