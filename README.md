# Bot Download (Pyrogram)

Bot privado de Telegram basado en **Pyrogram** y en el flujo de descarga de Pyro.DL. Acepta enlaces públicos de MediaFire, Google Drive, OK.ru y descargas directas HTTP/HTTPS.

## Funciones

- **MediaFire:** localiza el botón oficial de descarga y obtiene el enlace directo.
- **Google Drive:** admite enlaces públicos a archivos individuales (no carpetas) y gestiona la confirmación de descarga cuando Google la solicita.
- **OK.ru:** intenta descargar vídeos públicos mediante yt-dlp, incluidos enlaces `/video/` y `/videoembed/`.
- **Enlaces directos:** descarga archivos accesibles mediante HTTP o HTTPS.
- **Bienvenida:** el propietario puede guardar una foto o GIF con `/setwelcome` y quitarla con `/clearwelcome`.
- **Límite de descarga:** 4096 MB (4 GiB) por defecto; configurable con `MAX_FILE_SIZE_MB`.
- **Entrega:** los archivos de vídeo reconocidos se envían mediante `send_video`; los demás tipos se envían como documento.
- **Privacidad:** solo los IDs incluidos en `ALLOWED_USERS` pueden utilizar las descargas.

## Variables de entorno

Configura en Render:

- `BOT_TOKEN`: token creado con BotFather.
- `API_ID`: API ID de Telegram obtenido en https://my.telegram.org.
- `API_HASH`: API hash de Telegram obtenido en https://my.telegram.org.
- `ALLOWED_USERS`: IDs autorizados separados por comas para usar descargas.
- El primer ID de `ALLOWED_USERS` se reconoce automáticamente como propietario para configurar la bienvenida; no necesitas agregar otra variable. Si quieres elegir otro propietario, puedes definir opcionalmente `OWNER_ID`.
- `MAX_FILE_SIZE_MB`: límite de descarga en MB (por defecto 4096).

Render proporciona `PORT` automáticamente.

## Despliegue en Render

El servicio ejecuta `python app.py` y mantiene una ruta HTTP `/` para la comprobación de salud. Añade las variables anteriores en el panel de Render. `OWNER_ID` es opcional; por defecto se usa el primer ID de `ALLOWED_USERS`. Ya no se utiliza webhook ni `WEBHOOK_SECRET`: Pyrogram se conecta a Telegram mediante su sesión de bot.

## Límites importantes

El límite de 4 GiB se aplica a la **descarga**, no garantiza que Render tenga suficiente disco temporal, tiempo de ejecución o ancho de banda. El plan gratuito de Render puede no ser adecuado para archivos grandes y puede suspender servicios inactivos.

Los vídeos de más de aproximadamente 2 GB no se pueden enviar como un único vídeo mediante este flujo. Para archivos grandes hace falta un servidor con almacenamiento y recursos suficientes, además de respetar los límites de subida de Telegram. El código no convierte otros tipos de archivo en vídeos ni divide los vídeos en documentos.

El comando `/start` muestra la bienvenida a cualquier usuario. Las descargas siguen limitadas a `ALLOWED_USERS`. Para configurar la bienvenida, responde a una foto o GIF con `/setwelcome` (puedes añadir el texto después del comando); `/clearwelcome` restaura el saludo predeterminado. El archivo de configuración se guarda en el disco local de Render, por lo que puede perderse si el servicio reinicia o se vuelve a desplegar sin disco persistente.

Los enlaces deben ser públicos. No se eluden contraseñas, CAPTCHA, inicios de sesión ni restricciones de acceso. La compatibilidad puede variar si los proveedores cambian sus páginas.

## Relación con Pyro.DL

Este proyecto toma como referencia el flujo de Pyro.DL 1.0, desarrollado por Jean Diaz. Pyro.DL se distribuye bajo licencia MIT; se conserva el aviso de licencia original en `LICENSE-PYRO-DL`. La integración actualiza y reorganiza el mecanismo para el despliegue de este bot.
