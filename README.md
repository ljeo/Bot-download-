# Bot Download

Bot privado de Telegram para procesar enlaces públicos de MediaFire y TeraBox cuando sean compatibles con yt-dlp. Solo procesa usuarios incluidos en `ALLOWED_USERS`.

## Variables de entorno

- `BOT_TOKEN`: token del bot de Telegram.
- `ALLOWED_USERS`: IDs autorizados separados por comas.
- `MAX_FILE_SIZE_MB`: tamaño máximo (por defecto 45 MB).
- `DOWNLOAD_TIMEOUT`: reservado para configurar límites operativos (por defecto 300 segundos).

## Render

Crear un Background Worker desde este repositorio. El archivo `render.yaml` configura el servicio y solicita los secretos al desplegar.

Los archivos se guardan temporalmente y se eliminan al terminar cada operación. La compatibilidad de cada enlace depende de los extractores disponibles y de las condiciones de la plataforma. El bot no inicia sesión en cuentas de terceros ni evita contraseñas, CAPTCHA, paywalls o controles de acceso.

## Nota de compatibilidad

MediaFire y TeraBox pueden cambiar sus páginas y mecanismos de descarga. La primera versión utiliza yt-dlp sin cookies ni credenciales; por tanto, algunos enlaces, especialmente de TeraBox, podrían no ser compatibles y requerirán una integración oficial o autorizada.
