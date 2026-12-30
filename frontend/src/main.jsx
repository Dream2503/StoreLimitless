/** Bootstrap the React application after resolving the current cloud API tunnel. */
import {StrictMode} from "react";
import {createRoot} from "react-dom/client";
import "./index.css";
import App from "./App.jsx";
import {restoreReloadIndicator} from "./pullToRefresh.js";
import {installApiFetchRecovery, installTunnelUpdates} from "./api.js";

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
    installTunnelUpdates();

    // Mount immediately. The API recovery layer retries the stable Worker while
    // the backend creates its first random Quick Tunnel and Cloudflare publishes DNS.
    createRoot(rootElement).render(
        <StrictMode>
            <App/>
        </StrictMode>,
    );
}

void startApplication();
