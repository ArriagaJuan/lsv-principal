# Monitor LSV

Aplicación de adquisición de velocidad y distancia con LSV, trigger Arduino y contador opcional.

## Iniciar en Windows

Instala Python y ejecuta `ejecutar.bat`. Este archivo prepara el entorno `.venv`, instala las dependencias de `requirements.txt` e inicia la aplicación.

Configura las conexiones y la carpeta de exportación desde la interfaz. Las preferencias se guardan en `config_ligero.json`, que es local y no debe subirse a Git.

El firmware está en `arduino/trigger_ttl_controller/trigger_ttl_controller.ino`.

## Archivos locales

Git excluye el entorno Python, la configuración del equipo, las mediciones y las carpetas de compilación y entrega. El ejecutable portable se distribuye por separado, por ejemplo como archivo de una Release.
