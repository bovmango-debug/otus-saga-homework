import uuid
import httpx
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional

app = FastAPI()
orders = {}
idempotency_store = {}

BILLING_URL = "http://billing-service:8000"
WAREHOUSE_URL = "http://warehouse-service:8000"
DELIVERY_URL = "http://delivery-service:8000"

class CreateOrderRequest(BaseModel):
    user_id: str
    item_id: str
    quantity: int
    amount: float
    slot_id: str

@app.get("/orders/{order_id}")
def get_order(order_id: str):
    if order_id not in orders:
        raise HTTPException(status_code=404, detail="Order not found")
    return orders[order_id]

@app.post("/orders")
async def create_order(
    req: CreateOrderRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")
):
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")

    if idempotency_key in idempotency_store:
        cached = idempotency_store[idempotency_key]
        if cached["state"] == "IN_PROGRESS":
            raise HTTPException(status_code=409, detail="Request is already in progress")
        return JSONResponse(status_code=cached["status_code"], content=cached["body"])

    idempotency_store[idempotency_key] = {"state": "IN_PROGRESS"}

    order_id = str(uuid.uuid4())
    orders[order_id] = {"order_id": order_id, "status": "PENDING", "details": req.dict()}

    async with httpx.AsyncClient(timeout=5.0) as client:
        pay_res = await client.post(f"{BILLING_URL}/pay", json={
            "order_id": order_id, "user_id": req.user_id, "amount": req.amount
        })
        if pay_res.status_code != 200:
            orders[order_id]["status"] = "CANCELLED_PAYMENT_FAILED"
            body = {"detail": "Payment failed"}
            idempotency_store[idempotency_key] = {"state": "DONE", "status_code": 400, "body": body}
            return JSONResponse(status_code=400, content=body)

        res_res = await client.post(f"{WAREHOUSE_URL}/reserve", json={
            "order_id": order_id, "item_id": req.item_id, "quantity": req.quantity
        })
        if res_res.status_code != 200:
            await client.post(f"{BILLING_URL}/refund", params={"order_id": order_id})
            orders[order_id]["status"] = "CANCELLED_OUT_OF_STOCK"
            body = {"detail": "Warehouse reservation failed, payment refunded"}
            idempotency_store[idempotency_key] = {"state": "DONE", "status_code": 400, "body": body}
            return JSONResponse(status_code=400, content=body)

        del_res = await client.post(f"{DELIVERY_URL}/book", json={
            "order_id": order_id, "slot_id": req.slot_id
        })
        if del_res.status_code != 200:
            await client.post(f"{WAREHOUSE_URL}/release", params={"order_id": order_id})
            await client.post(f"{BILLING_URL}/refund", params={"order_id": order_id})
            orders[order_id]["status"] = "CANCELLED_DELIVERY_UNAVAILABLE"
            body = {"detail": "Delivery booking failed, stock and payment rolled back"}
            idempotency_store[idempotency_key] = {"state": "DONE", "status_code": 400, "body": body}
            return JSONResponse(status_code=400, content=body)

    orders[order_id]["status"] = "COMPLETED"
    idempotency_store[idempotency_key] = {
        "state": "DONE",
        "status_code": 200,
        "body": orders[order_id]
    }
    return orders[order_id]
