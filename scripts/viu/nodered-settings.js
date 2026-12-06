module.exports = {
    uiHost: "127.0.0.1",
    uiPort: 1880,
    httpNodeRoot: false,
    httpRequestTimeout: 3000,
    flowFile: "flows.json",
    functionGlobalContext: { viuCrypto: require("node:crypto") },
    contextStorage: { default: { module: "memory" } },
    adminAuth: {
        type: "credentials",
        users: [{
            username: "admin",
            password: process.env.VIU_NODERED_PASSWORD_HASH,
            permissions: "*"
        }]
    },
    editorTheme: { projects: { enabled: false } },
    externalModules: { autoInstall: false }
};
