/** Bootstrap the React application after resolving the current cloud API tunnel. */
import {StrictMode} from "react";
import {createRoot} from "react-dom/client";
import "./index.css";
import App from "./App.jsx";
import {restoreReloadIndicator} from "./pullToRefresh.js";
import {initializeApiUrlUntilReady, installApiFetchRecovery} from "./api.js";

const rootElement = document.getElementById("root");

if (!rootElement) {
    throw new Error('Could not find the root element with id "root".');
}

async function startApplication() {
    // Restore a pull-to-refresh indicator before asynchronous tunnel discovery.
    restoreReloadIndicator();
    // Install recovery before startup discovery. The registry request itself is
    // hosted on Vercel and is deliberately excluded by the recovery layer.
    installApiFetchRecovery();

    // Discover the current random Quick Tunnel before React issues API requests.
    await initializeApiUrlUntilReady();

    // Do not poll the tunnel registry while the API is working. A failed API
    // request activates the fetch recovery layer, which checks the registry
    // once per second until it finds a reachable backend.
    createRoot(rootElement).render(
        <StrictMode>
            <App/>
        </StrictMode>,
    );
}

void startApplication();
