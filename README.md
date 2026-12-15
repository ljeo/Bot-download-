# Bot Download

Bot privado de Telegram para procesar enlaces públicos de MediaFire y TeraBox cuando sean compatibles con yt-dlp. Solo procesa usuarios incluidos en `ALLOWED_USERS`.

## Variables de entorno

- `BOT_TOKEN`: token del bot de Telegram.
- `WEBHOOK_SECRET`: secreto aleatorio para validar las llamadas del webhook de Telegram (solo letras, números, guion y guion bajo).
- `ALLOWED_USERS`: IDs autorizados separados por comas.
- `MAX_FILE_SIZE_MB`: tamaño máximo (por defecto 45 MB).

Render proporciona automáticamente `RENDER_EXTERNAL_URL` y `PORT`.

## Render (Web Service gratuito)

Conecta este repositorio como **Web Service**. El archivo `render.yaml` configura el servicio gratuito, la comprobación de salud y los comandos de instalación e inicio.

El bot usa un webhook HTTPS de Telegram. Después del primer despliegue, la aplicación registra automáticamente la URL pública de Render en Telegram. No configures un webhook manualmente ni ejecutes otra instancia del mismo bot con polling.

En Render, añade `BOT_TOKEN`, `WEBHOOK_SECRET` y `ALLOWED_USERS` como variables privadas. Para `WEBHOOK_SECRET`, genera una cadena larga aleatoria de letras y números (por ejemplo, 32 caracteres); no uses el token del bot como secreto.

## Límites y compatibilidad

Los servicios gratuitos de Render pueden entrar en reposo cuando no reciben tráfico. La primera petición después del reposo puede tardar en despertar, y Telegram puede reintentar la entrega del webhook. UptimeRobot puede comprobar la ruta raíz, pero no garantiza disponibilidad continua ni elimina los límites del plan gratuito.

Los archivos se guardan temporalmente y se eliminan al terminar cada operación. La compatibilidad de cada enlace depende de los extractores disponibles y de las condiciones de la plataforma. El bot no inicia sesión en cuentas de terceros ni evita contraseñas, CAPTCHA, paywalls o controles de acceso.

MediaFire y TeraBox pueden cambiar sus páginas y mecanismos de descarga. La primera versión utiliza yt-dlp sin cookies ni credenciales; por tanto, algunos enlaces, especialmente de TeraBox, podrían no ser compatibles y requerirán una integración oficial o autorizada.
