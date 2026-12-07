import os
import re
import time
import unicodedata
import requests
from fastapi import FastAPI, Request, HTTPException
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

app = FastAPI()

# Inicializar Firebase con tu llave de servicio
cred = credentials.Certificate("serviceAccountKey.json")
firebase_admin.initialize_app(cred)
db = firestore.client()

# Configuración de WhatsApp Cloud API
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID")
VERIFY_TOKEN = "mi_token_secreto_perfumes_ea"
ADMIN_PHONE = "584120779142"  
DATOS_BANCARIOS = {
    "PAGO_MOVIL": (
        "📲 *Datos Pago Móvil:*\n"
        "Banco: Banesco (0134)\n"
        "Teléfono: 0412-XXXXXXX\n"
        "C.I: V-XX.XXX.XXX\n\n"
        "Por favor, envía la *captura de pantalla* o foto del comprobante."
    ),
    "ZELLE": (
        "💵 *Datos Zelle:*\n"
        "Correo: pagos@perfumesea.com\n"
        "Titular: Ernis Arcia\n\n"
        "Por favor, envía la *captura de pantalla* del comprobante."
    ),
    "BINANCE": (
        "🟡 *Datos Binance Pay:*\n"
        "ID / Correo: pagos@perfumesea.com\n"
        "Alias: PerfumesEA\n\n"
        "Por favor, envía la *captura de pantalla* de la transferencia."
    ),
    "TRANSFERENCIA": (
        "🏦 *Transferencia Bancaria:*\n"
        "Banco: Mercantil\n"
        "Cuenta: 0105-XXXX-XX-XXXXXXXXXX\n"
        "Titular: Perfumes EA\n\n"
        "Por favor, envía el *comprobante* de pago."
    ),
}


# --- FUNCIONES DE CATÁLOGO Y STOCK (FIRESTORE) ---
def normalizar_texto(texto: str) -> str:
    texto = texto.lower().strip()
    texto = unicodedata.normalize("NFD", texto)
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


def obtener_catalogo_activo():
    docs = (
        db.collection("productos")
        .where(filter=FieldFilter("activo", "==", True))
        .stream()
    )
    catalogo = []
    for doc in docs:
        data = doc.to_dict()
        data["id"] = doc.id
        data["nombre_norm"] = normalizar_texto(data.get("nombre", ""))
        catalogo.append(data)
    return catalogo


def extraer_items_pedido(mensaje_texto: str, catalogo: list):
    texto_norm = normalizar_texto(mensaje_texto)
    items_encontrados = []
    ids_agregados = set()

    for prod in catalogo:
        nombre_norm = prod["nombre_norm"]
        if not nombre_norm or prod["id"] in ids_agregados:
            continue

        palabras_clave = [p for p in nombre_norm.split() if len(p) > 2]
        coincide = nombre_norm in texto_norm or (
            len(palabras_clave) >= 2
            and all(p in texto_norm for p in palabras_clave[:2])
        )

        if coincide and palabras_clave:
            patron_cant = rf"(?:(\d+)\s*(?:x\s*)?)?{re.escape(palabras_clave[0])}(?:\s*x?\s*(\d+))?"
            match = re.search(patron_cant, texto_norm)
            cantidad = 1
            if match:
                cant_str = match.group(1) or match.group(2)
                if cant_str and int(cant_str) > 0:
                    cantidad = int(cant_str)

            stock_disp = int(prod.get("stock", 0))
            if stock_disp <= 0:
                continue

            cantidad_final = min(cantidad, stock_disp)
            precio_unit = float(prod.get("precio_usd", 0))
            subtotal = round(precio_unit * cantidad_final, 2)

            items_encontrados.append(
                {
                    "producto_id": prod["id"],
                    "nombre": prod["nombre"],
                    "cantidad": cantidad_final,
                    "solicitado": cantidad,
                    "precio_usd": precio_unit,
                    "subtotal_usd": subtotal,
                }
            )
            ids_agregados.add(prod["id"])

    return items_encontrados


@firestore.transactional
def aprobar_pedido_y_descontar_stock(transaction, pedido_ref, items: list):
    productos_snapshots = []
    for item in items:
        prod_id = item.get("producto_id")
        if prod_id:
            prod_ref = db.collection("productos").document(prod_id)
            snap = prod_ref.get(transaction=transaction)
            productos_snapshots.append((prod_ref, item, snap))

    actualizaciones = []
    faltantes = []

    for prod_ref, item, snap in productos_snapshots:
        cantidad = int(item.get("cantidad", 1))
        nombre = item.get("nombre", prod_ref.id)

        if not snap.exists:
            faltantes.append(f"{nombre} (no encontrado)")
            continue

        stock_actual = int(snap.to_dict().get("stock", 0))
        if stock_actual < cantidad:
            faltantes.append(
                f"{nombre} (disponible: {stock_actual}, pedido: {cantidad})"
            )
            continue

        actualizaciones.append((prod_ref, stock_actual - cantidad))

    if faltantes:
        raise ValueError("Stock insuficiente para: " + ", ".join(faltantes))

    for prod_ref, nuevo_stock in actualizaciones:
        transaction.update(prod_ref, {"stock": nuevo_stock})

    transaction.update(
        pedido_ref,
        {
            "estado_pago": "VERIFICADO",
            "stock_descontado": True,
            "fecha_aprobacion": firestore.SERVER_TIMESTAMP,
        },
    )


# --- FUNCIONES AUXILIARES DE WHATSAPP ---
def enviar_mensaje_texto(telefono: str, texto: str):
    url = f"https://graph.facebook.com/v19.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": telefono,
        "type": "text",
        "text": {"body": texto},
    }
    requests.post(url, json=payload, headers=headers)


def enviar_botones(telefono: str, texto: str, botones: list):
    url = f"https://graph.facebook.com/v19.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": telefono,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": texto},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": b["id"], "title": b["title"]},
                    }
                    for b in botones
                ]
            },
        },
    }
    requests.post(url, json=payload, headers=headers)


def reenviar_imagen_admin(media_id: str, caption: str, pedido_id: str):
    url = f"https://graph.facebook.com/v19.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload_img = {
        "messaging_product": "whatsapp",
        "to": ADMIN_PHONE,
        "type": "image",
        "image": {"id": media_id, "caption": caption},
    }
    requests.post(url, json=payload_img, headers=headers)

    enviar_botones(
        ADMIN_PHONE,
        f"¿Confirmar pago del pedido *{pedido_id}*?",
        [
            {"id": f"APROBAR_{pedido_id}", "title": "✅ Aprobar Pago"},
            {"id": f"RECHAZAR_{pedido_id}", "title": "❌ Rechazar"},
        ],
    )


# --- WEBHOOK DE VERIFICACIÓN ---
@app.get("/webhook")
async def verificar_webhook(request: Request):
    params = request.query_params
    if params.get("hub.verify_token") == VERIFY_TOKEN:
        return int(params.get("hub.challenge"))
    raise HTTPException(status_code=403, detail="Token inválido")


# --- RECEPCIÓN DE MENSAJES Y MÁQUINA DE ESTADOS ---
@app.post("/webhook")
async def recibir_mensaje(request: Request):
    data = await request.json()
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        if "messages" not in entry:
            return {"status": "ignored"}

        mensaje = entry["messages"][0]
        remitente = mensaje["from"]
        tipo_msg = mensaje["type"]

        texto = ""
        boton_id = ""
        if tipo_msg == "text":
            texto = mensaje["text"]["body"].strip()
        elif tipo_msg == "interactive":
            boton_id = mensaje["interactive"]["button_reply"]["id"]

        # ==========================================================
        # FLUJO DEL ADMINISTRADOR (Paso 4: Aprobación y stock)
        # ==========================================================
        if remitente == ADMIN_PHONE:
            if boton_id.startswith("APROBAR_") or texto.upper().startswith("APROBAR "):
                pedido_id = (
                    boton_id.replace("APROBAR_", "", 1)
                    if boton_id
                    else texto.split(" ", 1)[1].strip()
                )
                pedido_ref = db.collection("pedidos").document(pedido_id)
                pedido_doc = pedido_ref.get()

                if not pedido_doc.exists:
                    enviar_mensaje_texto(
                        ADMIN_PHONE, f"⚠️ No existe el pedido *{pedido_id}*."
                    )
                    return {"status": "order_not_found"}

                datos_pedido = pedido_doc.to_dict()
                cliente_tel = datos_pedido["cliente_telefono"]

                if datos_pedido.get("stock_descontado") or datos_pedido.get("estado_pago") == "VERIFICADO":
                    enviar_mensaje_texto(
                        ADMIN_PHONE,
                        f"ℹ️ El pedido *{pedido_id}* ya fue aprobado previamente.",
                    )
                    return {"status": "already_approved"}

                items = datos_pedido.get("items", [])

                try:
                    transaction = db.transaction()
                    aprobar_pedido_y_descontar_stock(transaction, pedido_ref, items)
                except ValueError as err_stock:
                    enviar_mensaje_texto(
                        ADMIN_PHONE,
                        f"❌ *No se pudo aprobar {pedido_id}:*\n{err_stock}\n\nRevisa el inventario antes de confirmar.",
                    )
                    return {"status": "insufficient_stock"}

                db.collection("sesiones_whatsapp").document(cliente_tel).update(
                    {"estado": "ESPERANDO_MODALIDAD_ENTREGA"}
                )

                resumen_stock = "\n".join(
                    [f"• {i['nombre']}: -{i['cantidad']} und." for i in items]
                )
                enviar_mensaje_texto(
                    ADMIN_PHONE,
                    f"✅ Pedido *{pedido_id}* aprobado y stock descontado:\n{resumen_stock}",
                )

                # Paso 5: Notificar al cliente y preguntar entrega
                enviar_botones(
                    cliente_tel,
                    f"✅ *¡Pago verificado!* (Pedido #{pedido_id})\n\n¿Cómo deseas recibir tu pedido?",
                    [
                        {"id": "ENTREGA_RETIRO", "title": "🤝 Entrega / Retiro"},
                        {"id": "ENTREGA_AGENCIA", "title": "🚚 Envío por Agencia"},
                    ],
                )
            return {"status": "admin_processed"}

        # ==========================================================
        # FLUJO DEL CLIENTE (Pasos 1, 2, 3 y 5)
        # ==========================================================
        sesion_ref = db.collection("sesiones_whatsapp").document(remitente)
        sesion_doc = sesion_ref.get()
        sesion = sesion_doc.to_dict() if sesion_doc.exists else {"estado": "INICIO"}
        estado = sesion.get("estado", "INICIO")

        # PASO 1: Recepción del pedido, consulta a Firestore y pago
        if estado == "INICIO":
            catalogo = obtener_catalogo_activo()
            items = extraer_items_pedido(texto, catalogo)

            if not items:
                enviar_mensaje_texto(
                    remitente,
                    "👋 ¡Hola! Bienvenido a *Perfumes EA*.\n"
                    "No logré identificar un perfume disponible en tu mensaje. Escríbenos el nombre del perfume y cantidad (o visita nuestra tienda: https://perfumes-ea-8df66.web.app/).",
                )
                return {"status": "no_items_matched"}

            total_usd = round(sum(item["subtotal_usd"] for item in items), 2)
            pedido_id = f"PED-{remitente[-4:]}-{int(time.time()) % 10000}"

            db.collection("pedidos").document(pedido_id).set(
                {
                    "cliente_telefono": remitente,
                    "detalle_texto": texto,
                    "items": items,
                    "total_usd": total_usd,
                    "estado_pago": "PENDIENTE",
                    "estado_pedido": "ESPERANDO_METODO_PAGO",
                    "stock_descontado": False,
                    "fecha": firestore.SERVER_TIMESTAMP,
                }
            )

            sesion_ref.set(
                {
                    "estado": "ESPERANDO_METODO_PAGO",
                    "pedido_actual_id": pedido_id,
                }
            )

            lineas_items = "\n".join(
                [
                    f"• {i['cantidad']}x {i['nombre']} — *${i['subtotal_usd']:.2f}*"
                    for i in items
                ]
            )
            resumen = (
                f"🛍️ *Resumen de tu pedido (#{pedido_id}):*\n"
                f"{lineas_items}\n"
                f"💰 *Total a pagar: ${total_usd:.2f} USD*\n\n"
                f"Selecciona tu método de pago (botón o número):\n"
                f"1️⃣ Pago Móvil\n"
                f"2️⃣ Zelle\n"
                f"3️⃣ Binance Pay"
            )

            enviar_botones(
                remitente,
                resumen,
                [
                    {"id": "PAGO_MOVIL", "title": "1. Pago Móvil"},
                    {"id": "ZELLE", "title": "2. Zelle"},
                    {"id": "BINANCE", "title": "3. Binance Pay"},
                ],
            )

        # PASO 2: Envío de datos bancarios según elección
        elif estado == "ESPERANDO_METODO_PAGO":
            seleccion = boton_id or texto.upper()
            metodo = None
            if "1" in seleccion or "MOVIL" in seleccion or "MÓVIL" in seleccion:
                metodo = "PAGO_MOVIL"
            elif "2" in seleccion or "ZELLE" in seleccion:
                metodo = "ZELLE"
            elif "3" in seleccion or "BINANCE" in seleccion:
                metodo = "BINANCE"
            elif "TRANSFERENCIA" in seleccion:
                metodo = "TRANSFERENCIA"

            if metodo:
                pedido_id = sesion["pedido_actual_id"]
                db.collection("pedidos").document(pedido_id).update(
                    {"metodo_pago": metodo}
                )
                sesion_ref.update({"estado": "ESPERANDO_COMPROBANTE"})
                enviar_mensaje_texto(remitente, DATOS_BANCARIOS[metodo])
            else:
                enviar_mensaje_texto(
                    remitente,
                    "⚠️ Por favor selecciona una opción válida: *Pago Móvil*, *Zelle*, *Binance* o *Transferencia*.",
                )

        # PASO 3: Captura de imagen y reenvío al administrador
        elif estado == "ESPERANDO_COMPROBANTE":
            if tipo_msg == "image":
                media_id = mensaje["image"]["id"]
                pedido_id = sesion["pedido_actual_id"]
                pedido = db.collection("pedidos").document(pedido_id).get().to_dict()

                db.collection("pedidos").document(pedido_id).update(
                    {"comprobante_media_id": media_id}
                )
                sesion_ref.update({"estado": "ESPERANDO_APROBACION"})

                enviar_mensaje_texto(
                    remitente,
                    "⏳ *Comprobante recibido.* Estamos validando tu pago con administración. Te avisaremos en unos minutos.",
                )

                caption_admin = (
                    f"🔔 *NUEVO COMPROBANTE DE PAGO*\n"
                    f"🆔 Pedido: *{pedido_id}*\n"
                    f"📱 Cliente: +{remitente}\n"
                    f"💳 Método: *{pedido.get('metodo_pago')}*\n"
                    f"💵 Total: *${pedido.get('total_usd', 0):.2f} USD*\n"
                    f"📦 Detalle: {pedido.get('detalle_texto')}"
                )
                reenviar_imagen_admin(media_id, caption_admin, pedido_id)
            else:
                enviar_mensaje_texto(
                    remitente,
                    "📸 Por favor envíanos una *imagen o captura de pantalla* del comprobante de pago para poder verificarlo.",
                )

        # PASO 5 (Parte B): Coordinación de entrega o envío
        elif estado == "ESPERANDO_MODALIDAD_ENTREGA":
            opcion = boton_id or texto.upper()
            pedido_id = sesion["pedido_actual_id"]

            if "RETIRO" in opcion or "ENTREGA" in opcion:
                db.collection("pedidos").document(pedido_id).update(
                    {"tipo_entrega": "RETIRO"}
                )
                sesion_ref.update({"estado": "ESPERANDO_DATOS_ENTREGA"})
                enviar_mensaje_texto(
                    remitente,
                    "🤝 Perfecto. Indícanos por favor:\n- *Zona o punto de encuentro*\n- *Hora aproximada* en la que deseas recibir/retirar.",
                )

            elif "AGENCIA" in opcion or "ENVIO" in opcion or "ENVÍO" in opcion:
                db.collection("pedidos").document(pedido_id).update(
                    {"tipo_entrega": "AGENCIA"}
                )
                sesion_ref.update({"estado": "ESPERANDO_DATOS_ENTREGA"})
                enviar_mensaje_texto(
                    remitente,
                    "🚚 *Envío Nacional (MRW / Zoom)*\nPor favor envíanos en un solo mensaje:\n"
                    "1. Agencia (*MRW* o *Zoom*) y código/nombre de oficina\n"
                    "2. Nombre y Apellido\n"
                    "3. Cédula de Identidad\n"
                    "4. Número de Teléfono",
                )
            else:
                enviar_mensaje_texto(
                    remitente,
                    "Por favor indica si deseas *Entrega/Retiro* o *Envío por Agencia*.",
                )

        elif estado == "ESPERANDO_DATOS_ENTREGA":
            pedido_id = sesion["pedido_actual_id"]
            db.collection("pedidos").document(pedido_id).update(
                {
                    "datos_entrega": texto,
                    "estado_pedido": "LISTO_PARA_DESPACHO",
                }
            )
            sesion_ref.update({"estado": "INICIO", "pedido_actual_id": None})

            enviar_mensaje_texto(
                remitente,
                "🎉 *¡Todo listo!* Hemos registrado tus datos de entrega. Muchas gracias por comprar en *Perfumes EA*.",
            )
            enviar_mensaje_texto(
                ADMIN_PHONE,
                f"📦 *DATOS DE ENTREGA RECIBIDOS ({pedido_id}):*\nCliente: +{remitente}\n{texto}",
            )

    except Exception as e:
        print(f"Error procesando mensaje: {e}")

    return {"status": "ok"}