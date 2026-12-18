# Bot Download

Bot privado de Telegram para descargar enlaces públicos de MediaFire y TeraBox. Solo procesa usuarios incluidos en ALLOWED_USERS.

## Funciones

- MediaFire: primero intenta resolver el enlace con yt-dlp y, si falla, usa un descargador alternativo que obtiene el enlace desde el botón oficial de descarga.
- TeraBox: utiliza yt-dlp cuando el enlace es compatible.
- Límite de descarga predeterminado: 4096 MB (4 GiB). Se puede cambiar con MAX_FILE_SIZE_MB.
- Los archivos de hasta 50 MB se envían como **vídeo** mediante send_video, con reproducción en streaming habilitada. Los vídeos mayores se descargan si no superan el límite configurado, pero el Bot API alojado de Telegram no permite enviarlos como un único vídeo.

## Variables de entorno

- BOT_TOKEN: token del bot de Telegram.
- WEBHOOK_SECRET: secreto aleatorio para validar las llamadas del webhook de Telegram.
- ALLOWED_USERS: IDs autorizados separados por comas.
- MAX_FILE_SIZE_MB: tamaño máximo de descarga en MB (por defecto 4096).

Render proporciona automáticamente RENDER_EXTERNAL_URL y PORT.

## Render

Conecta este repositorio como Web Service. El archivo render.yaml configura el servicio, la comprobación de salud y los comandos de instalación e inicio.

El bot usa un webhook HTTPS de Telegram. Después del primer despliegue, la aplicación registra automáticamente la URL pública de Render en Telegram. No configures un webhook manualmente ni ejecutes otra instancia del mismo bot con polling.

En Render, añade BOT_TOKEN, WEBHOOK_SECRET y ALLOWED_USERS como variables privadas. Para WEBHOOK_SECRET, genera una cadena larga aleatoria; no uses el token del bot como secreto.

## Importante sobre archivos grandes

El Bot API alojado por Telegram permite actualmente subir documentos de hasta 50 MB por archivo. Por eso el bot divide las descargas mayores en partes numeradas de 49 MiB. Después de descargarlas todas, se pueden unir en orden:

- Windows: copy /b nombre.part001+nombre.part002+... archivo_final
- Linux/macOS: cat nombre.part* > archivo_final

El límite de 4 GiB es el límite configurado en el programa, no una garantía de que cualquier instancia de alojamiento pueda almacenar temporalmente un archivo de ese tamaño. El plan gratuito de Render tiene recursos y almacenamiento temporal limitados; para archivos cercanos a 4 GiB se necesita un servicio con suficiente disco temporal, memoria y tiempo de ejecución. Los archivos temporales se eliminan al terminar cada operación o cuando falla.

El bot no inicia sesión en cuentas de terceros ni evita contraseñas, CAPTCHA, paywalls o controles de acceso. La compatibilidad depende de los extractores y de los cambios que hagan MediaFire o TeraBox en sus páginas.
