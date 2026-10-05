// SPDX-License-Identifier: GPL-2.0
/*
 * Huddly H3BA (USB to PoE Network Adapter) driver — reverse-engineering skeleton.
 *
 * NOTE: superseded in practice by binding 2bd9:ba5e to the in-kernel lan78xx
 * driver (the H3BA contains a Microchip LAN7800). This module remains as a
 * base for protocol work against the vendor-specific endpoints. It claims no
 * network interface; it just logs traffic seen on the bulk/interrupt pipes.
 *
 * USB ID: 2bd9:ba5e, vendor-specific interface class 0xff.
 */

#include <linux/module.h>
#include <linux/usb.h>

#define HUDDLY_VENDOR_ID	0x2bd9
#define HUDDLY_H3BA_PRODUCT_ID	0xba5e

#define H3BA_BULK_BUF_SIZE	4096
#define H3BA_INTR_BUF_SIZE	16

/* Endpoint addresses are discovered from the active altsetting; these are
 * fallbacks only, matching what the hardware currently enumerates. */
#define H3BA_EP_BULK_IN		0x81
#define H3BA_EP_BULK_OUT	0x02
#define H3BA_EP_INTR_IN		0x83

struct h3ba_dev {
	struct usb_device *udev;
	struct usb_interface *intf;

	struct urb *bulk_in_urb;
	struct urb *intr_urb;
	unsigned char *bulk_in_buf;
	unsigned char *intr_buf;
	dma_addr_t bulk_in_dma;
	dma_addr_t intr_dma;

	__u8 ep_bulk_in;
	__u8 ep_intr_in;
	__u8 intr_interval;

	bool disconnecting;
};

static const struct usb_device_id h3ba_id_table[] = {
	{ USB_DEVICE(HUDDLY_VENDOR_ID, HUDDLY_H3BA_PRODUCT_ID) },
	{ }
};
MODULE_DEVICE_TABLE(usb, h3ba_id_table);

static int h3ba_resubmit_bulk_in(struct h3ba_dev *dev);
static int h3ba_resubmit_intr(struct h3ba_dev *dev);

static void h3ba_bulk_in_complete(struct urb *urb)
{
	struct h3ba_dev *dev = urb->context;

	if (dev->disconnecting)
		return;

	switch (urb->status) {
	case 0:
		if (urb->actual_length > 0)
			dev_dbg(&dev->intf->dev, "bulk IN %u bytes\n",
				urb->actual_length);
		break;
	/* Device removed or endpoint halted: stop quietly, disconnect()
	 * handles teardown. */
	case -ENOENT:
	case -ECONNRESET:
	case -ESHUTDOWN:
		return;
	case -EPIPE:
		dev_warn(&dev->intf->dev, "bulk IN stalled\n");
		usb_clear_halt(dev->udev, urb->pipe);
		break;
	default:
		dev_warn(&dev->intf->dev, "bulk IN status %d\n", urb->status);
	}

	h3ba_resubmit_bulk_in(dev);
}

static void h3ba_intr_complete(struct urb *urb)
{
	struct h3ba_dev *dev = urb->context;

	if (dev->disconnecting)
		return;

	switch (urb->status) {
	case 0:
		if (urb->actual_length > 0)
			dev_dbg(&dev->intf->dev, "intr %u bytes\n",
				urb->actual_length);
		break;
	case -ENOENT:
	case -ECONNRESET:
	case -ESHUTDOWN:
		return;
	case -EPIPE:
		usb_clear_halt(dev->udev, urb->pipe);
		break;
	default:
		dev_warn(&dev->intf->dev, "intr status %d\n", urb->status);
	}

	h3ba_resubmit_intr(dev);
}

static int h3ba_resubmit_bulk_in(struct h3ba_dev *dev)
{
	int ret;

	usb_fill_bulk_urb(dev->bulk_in_urb, dev->udev,
			  usb_rcvbulkpipe(dev->udev, dev->ep_bulk_in),
			  dev->bulk_in_buf, H3BA_BULK_BUF_SIZE,
			  h3ba_bulk_in_complete, dev);
	dev->bulk_in_urb->transfer_dma = dev->bulk_in_dma;
	dev->bulk_in_urb->transfer_flags |= URB_NO_TRANSFER_DMA_MAP;

	ret = usb_submit_urb(dev->bulk_in_urb, GFP_ATOMIC);
	if (ret && ret != -EPERM)
		dev_err(&dev->intf->dev, "bulk IN submit failed: %d\n", ret);
	return ret;
}

static int h3ba_resubmit_intr(struct h3ba_dev *dev)
{
	int ret;

	usb_fill_int_urb(dev->intr_urb, dev->udev,
			 usb_rcvintpipe(dev->udev, dev->ep_intr_in),
			 dev->intr_buf, H3BA_INTR_BUF_SIZE,
			 h3ba_intr_complete, dev,
			 dev->intr_interval);
	dev->intr_urb->transfer_dma = dev->intr_dma;
	dev->intr_urb->transfer_flags |= URB_NO_TRANSFER_DMA_MAP;

	ret = usb_submit_urb(dev->intr_urb, GFP_ATOMIC);
	if (ret && ret != -EPERM)
		dev_err(&dev->intf->dev, "intr submit failed: %d\n", ret);
	return ret;
}

static int h3ba_find_endpoints(struct h3ba_dev *dev)
{
	struct usb_host_interface *alt;
	const struct usb_endpoint_descriptor *ep_desc;
	int i;

	alt = dev->intf->cur_altsetting;
	for (i = 0; i < alt->desc.bNumEndpoints; i++) {
		ep_desc = &alt->endpoint[i].desc;
		if (usb_endpoint_is_bulk_in(ep_desc))
			dev->ep_bulk_in = ep_desc->bEndpointAddress;
		else if (usb_endpoint_is_int_in(ep_desc)) {
			dev->ep_intr_in = ep_desc->bEndpointAddress;
			dev->intr_interval = ep_desc->bInterval;
		}
	}

	if (!dev->ep_bulk_in || !dev->ep_intr_in) {
		dev_err(&dev->intf->dev,
			"expected bulk IN + interrupt IN endpoints, got bulk=0x%02x intr=0x%02x\n",
			dev->ep_bulk_in, dev->ep_intr_in);
		return -ENODEV;
	}
	return 0;
}

static int h3ba_start_io(struct h3ba_dev *dev)
{
	int ret;

	ret = h3ba_resubmit_bulk_in(dev);
	if (ret)
		return ret;

	return h3ba_resubmit_intr(dev);
}

static void h3ba_stop_io(struct h3ba_dev *dev)
{
	usb_kill_urb(dev->bulk_in_urb);
	usb_kill_urb(dev->intr_urb);
}

static int h3ba_probe(struct usb_interface *intf,
		      const struct usb_device_id *id)
{
	struct usb_device *udev = interface_to_usbdev(intf);
	struct h3ba_dev *dev;
	int ret;

	if (udev->speed < USB_SPEED_SUPER)
		dev_warn(&intf->dev,
			 "device not at SuperSpeed; link may be unreliable\n");

	dev = kzalloc(sizeof(*dev), GFP_KERNEL);
	if (!dev)
		return -ENOMEM;

	dev->udev = usb_get_dev(udev);
	dev->intf = intf;
	dev->ep_bulk_in = H3BA_EP_BULK_IN;
	dev->ep_intr_in = H3BA_EP_INTR_IN;

	ret = h3ba_find_endpoints(dev);
	if (ret)
		goto err_free;

	dev->bulk_in_buf = usb_alloc_coherent(dev->udev, H3BA_BULK_BUF_SIZE,
					      GFP_KERNEL, &dev->bulk_in_dma);
	dev->intr_buf = usb_alloc_coherent(dev->udev, H3BA_INTR_BUF_SIZE,
					   GFP_KERNEL, &dev->intr_dma);
	dev->bulk_in_urb = usb_alloc_urb(0, GFP_KERNEL);
	dev->intr_urb = usb_alloc_urb(0, GFP_KERNEL);
	if (!dev->bulk_in_buf || !dev->intr_buf ||
	    !dev->bulk_in_urb || !dev->intr_urb) {
		ret = -ENOMEM;
		goto err_resources;
	}

	usb_set_intfdata(intf, dev);

	ret = usb_set_interface(dev->udev,
				intf->cur_altsetting->desc.bInterfaceNumber, 0);
	if (ret) {
		dev_err(&intf->dev, "cannot set interface 0: %d\n", ret);
		goto err_intfdata;
	}

	ret = h3ba_start_io(dev);
	if (ret) {
		dev_err(&intf->dev, "failed to start USB I/O: %d\n", ret);
		goto err_intfdata;
	}

	dev_info(&intf->dev,
		 "Huddly H3BA listening (SN %s, bulk=0x%02x intr=0x%02x)\n",
		 udev->serial ?: "unknown", dev->ep_bulk_in, dev->ep_intr_in);
	return 0;

err_intfdata:
	usb_set_intfdata(intf, NULL);
err_resources:
	usb_free_urb(dev->bulk_in_urb);
	usb_free_urb(dev->intr_urb);
	if (dev->bulk_in_buf)
		usb_free_coherent(dev->udev, H3BA_BULK_BUF_SIZE,
				  dev->bulk_in_buf, dev->bulk_in_dma);
	if (dev->intr_buf)
		usb_free_coherent(dev->udev, H3BA_INTR_BUF_SIZE,
				  dev->intr_buf, dev->intr_dma);
err_free:
	usb_put_dev(dev->udev);
	kfree(dev);
	return ret;
}

static void h3ba_disconnect(struct usb_interface *intf)
{
	struct h3ba_dev *dev = usb_get_intfdata(intf);

	if (!dev)
		return;

	/* Flag first so completion handlers stop resubmitting, then kill —
	 * usb_kill_urb() guarantees all handlers have finished on return. */
	dev->disconnecting = true;
	h3ba_stop_io(dev);

	usb_set_intfdata(intf, NULL);
	usb_free_urb(dev->bulk_in_urb);
	usb_free_urb(dev->intr_urb);
	usb_free_coherent(dev->udev, H3BA_BULK_BUF_SIZE,
			  dev->bulk_in_buf, dev->bulk_in_dma);
	usb_free_coherent(dev->udev, H3BA_INTR_BUF_SIZE,
			  dev->intr_buf, dev->intr_dma);
	usb_put_dev(dev->udev);
	kfree(dev);

	dev_info(&intf->dev, "Huddly H3BA disconnected\n");
}

static int h3ba_suspend(struct usb_interface *intf, pm_message_t message)
{
	struct h3ba_dev *dev = usb_get_intfdata(intf);

	h3ba_stop_io(dev);
	return 0;
}

static int h3ba_resume(struct usb_interface *intf)
{
	struct h3ba_dev *dev = usb_get_intfdata(intf);

	dev->disconnecting = false;
	return h3ba_start_io(dev);
}

static struct usb_driver h3ba_driver = {
	.name		= "huddly_h3ba",
	.id_table	= h3ba_id_table,
	.probe		= h3ba_probe,
	.disconnect	= h3ba_disconnect,
	.suspend	= h3ba_suspend,
	.resume		= h3ba_resume,
	.supports_autosuspend = 1,
};

module_usb_driver(h3ba_driver);

MODULE_AUTHOR("HUDDLY project contributors");
MODULE_DESCRIPTION("Huddly H3BA USB-to-PoE adapter (protocol RE skeleton)");
MODULE_LICENSE("GPL");
