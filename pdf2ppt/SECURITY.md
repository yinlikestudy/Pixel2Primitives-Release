# Deployment boundaries

FigureSlide is a single-process utility for trusted documents. Its default listener is loopback. The built-in Flask server is intended for local use. The app reads a complete uploaded PDF on the host where it runs. It does not call external model services. A selection is a visual crop, not a secure redaction. Check exported content before distributing slides.

Uploaded PDFs and the latest export are stored in a private job directory. The server associates random document IDs with a browser session. Restarting the process invalidates the session. Use the close button to delete an idle job. Idle folders expire after 24 hours by default, with a sweep at startup and every ten minutes during operation. The cleanup process removes only folders marked by this application. Use a dedicated jobs root for each server.

The web API does not provide shell execution, host filesystem browsing, custom interventions, or global submission listings. A local operator can inspect conversion logs under the jobs root. Logs and filenames may contain sensitive information.

For a shared installation, use authenticated HTTPS, isolate parsing and rendering from sensitive files and networks, enforce CPU, memory, storage and request limits, update your native PDF and office packages, and replace the development server. Use a single application process for this in-memory queue. Configure any reverse proxy to preserve cookies, allow the upload size, and strip a path prefix ending in a slash.

Report security issues privately to the project maintainers. Include only synthetic data when demonstrating a failure.
